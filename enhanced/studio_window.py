"""Find a Studio window by studio_id and bring it to the front around tools that need focus."""
from contextlib import contextmanager
import json
import subprocess
import sys
import threading
import time

# Studio throttles rendering and drops synthetic input while it is in the background:
# captures come out dark and mouse/keyboard calls time out. These tools get focus first.
FOCUS_TOOLS = frozenset({"screen_capture", "video_capture", "user_mouse_input", "user_keyboard_input"})
SETTLE_SECONDS = 0.25
_cache = {}
_user = None


def user32():
    global _user
    if _user is None:
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL("user32", use_last_error=True)
        for name, args, result in (
            ("GetForegroundWindow", (), wintypes.HWND),
            ("SetForegroundWindow", (wintypes.HWND,), wintypes.BOOL),
            ("BringWindowToTop", (wintypes.HWND,), wintypes.BOOL),
            ("IsWindow", (wintypes.HWND,), wintypes.BOOL),
            ("IsIconic", (wintypes.HWND,), wintypes.BOOL),
            ("ShowWindow", (wintypes.HWND, ctypes.c_int), wintypes.BOOL),
            ("GetWindowThreadProcessId", (wintypes.HWND, ctypes.c_void_p), wintypes.DWORD),
            ("AttachThreadInput", (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL), wintypes.BOOL),
        ):
            function = getattr(user, name)
            function.argtypes, function.restype = args, result
        _user = user
    return _user


def studio_title(workbench, studio):
    reply = workbench.read_rpc("tools/call", {"name": "list_roblox_studios", "arguments": {}})
    windows = json.loads(reply["content"][0]["text"])["studios"]
    place = next((entry for entry in windows if entry["id"] == studio), None)
    name = (place.get("name") or place.get("file")) if place else None
    if not name:
        raise ValueError("Select a named Studio window")
    title = name.split(" (placeId: ", 1)[0]
    titles = [(entry.get("name") or entry.get("file") or "").split(" (placeId: ", 1)[0] for entry in windows]
    if titles.count(title) != 1:
        raise ValueError("Studio windows with identical titles cannot be targeted")
    return title + " - Roblox Studio", place


def window_handle(title):
    # Exact title match; the title is only passed as data, never as script text.
    lookup = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "Get-Process RobloxStudioBeta | ForEach-Object { "
         "if ($_.MainWindowHandle) { @{title=$_.MainWindowTitle;window=[long]$_.MainWindowHandle} | ConvertTo-Json -Compress } }"],
        capture_output=True, text=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
    handles = [row["window"] for line in lookup.stdout.splitlines() if line.strip()
               if (row := json.loads(line))["title"] == title]
    if len(handles) != 1:
        raise ValueError("Expected one local Studio window with title " + title)
    return handles[0]


def find_window(workbench, studio):
    cached = _cache.get(studio)
    if cached and user32().IsWindow(cached):
        return cached
    title, _ = studio_title(workbench, studio)
    _cache[studio] = window_handle(title)
    return _cache[studio]


def bring_to_front(window):
    """Make window the foreground window. Returns True when it is."""
    import ctypes
    user = user32()
    if user.GetForegroundWindow() == window:
        return True
    if user.IsIconic(window):
        user.ShowWindow(window, 9)  # SW_RESTORE
    # Windows only lets the thread that owns the foreground hand it over: borrow its input queue.
    current = ctypes.windll.kernel32.GetCurrentThreadId()
    owner = user.GetWindowThreadProcessId(user.GetForegroundWindow(), None)
    attached = owner and owner != current and user.AttachThreadInput(current, owner, True)
    try:
        user.BringWindowToTop(window)
        user.SetForegroundWindow(window)
    finally:
        if attached:
            user.AttachThreadInput(current, owner, False)
    return user.GetForegroundWindow() == window


class StudioRPC:
    """Wrap the bridge given to the Workbench: its own capture/input calls (playtests, contact sheets) get focus,
    and every path that starts or stops Play (playtests, scenarios, repro) respects the Play queue."""
    supports_read_retry = True

    def __init__(self, bridge, enabled=True):
        self.bridge, self.enabled, self.workbench = bridge, enabled, None

    def request(self, method, params, client_id=None, timeout=180, read_only=False, on_late=None):
        name = params.get("name") if method == "tools/call" else None
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name == "start_stop_play" and self.workbench is not None and arguments.get("studio_id"):
            self.workbench.play_queue.check(arguments["studio_id"])
        with focus_for(self.workbench, arguments.get("studio_id"), name, arguments, self.enabled):
            return self.bridge.request(method, params, client_id, timeout, read_only=read_only, on_late=on_late)


def focus_for(workbench, studio, name, arguments, enabled=True):
    """Focus context for one native call: video_capture keeps focus from its start until its stop."""
    pin = arguments.get("is_start") is True if name == "video_capture" else None
    return focused(workbench, studio, enabled and name in FOCUS_TOOLS, pin=pin)


# One focus hand-off for the whole process: consecutive calls (playtest steps, a recording) keep Studio in front,
# and focus goes back RESTORE_DELAY seconds after the last one, only if Studio is still the foreground window.
RESTORE_DELAY = 2.0
PIN_LIMIT = 600.0
_focus = {"lock": threading.Lock(), "depth": 0, "previous": None, "window": None, "pinned": False, "timer": None}


def _schedule_restore(delay):
    if _focus["timer"]:
        _focus["timer"].cancel()
    timer = threading.Timer(delay, _restore)
    timer.daemon = True
    _focus["timer"] = timer
    timer.start()


def _restore():
    with _focus["lock"]:
        if _focus["depth"]:
            return
        previous, window = _focus["previous"], _focus["window"]
        _focus.update(previous=None, window=None, pinned=False, timer=None)
    try:
        user = user32()
        # If someone clicked elsewhere meanwhile, leave their choice alone.
        if previous and user.IsWindow(previous) and user.GetForegroundWindow() == window:
            bring_to_front(previous)
    except Exception:
        pass


@contextmanager
def focused(workbench, studio, enabled=True, pin=None):
    """Bring the Studio window forward for the call and give focus back a little later. Best effort.

    pin=True keeps focus after the call (until a later call with pin=False, or PIN_LIMIT seconds)."""
    if not enabled or sys.platform != "win32" or not studio:
        yield None
        return
    try:
        user = user32()
        window = find_window(workbench, studio)
        with _focus["lock"]:
            if _focus["timer"]:
                _focus["timer"].cancel()
                _focus["timer"] = None
            current = user.GetForegroundWindow()
            if _focus["window"] != window:
                # First call, or another Studio window: remember what the user had in front.
                if _focus["window"] is None:
                    _focus["previous"] = current if current != window else None
                _focus["window"] = window
            _focus["depth"] += 1
    except Exception:
        yield None
        return
    try:
        try:
            moved = current != window and bring_to_front(window)
        except Exception:
            moved = False
        if moved:
            time.sleep(SETTLE_SECONDS)
        yield window
    finally:
        with _focus["lock"]:
            _focus["depth"] -= 1
            if pin is not None:
                _focus["pinned"] = pin
            if _focus["depth"] == 0:
                _schedule_restore(PIN_LIMIT if _focus["pinned"] else RESTORE_DELAY)
