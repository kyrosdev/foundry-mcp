"""Find a Studio window by studio_id and keep it usable for captures and input, without taking the user's focus."""
import json
import subprocess
import sys
import time

# Since 2026-12-16 Studio renders at full rate and takes synthetic input behind other windows while an agent works
# (measured that day's build: captures, video, keys and clicks). Only a minimized window still needs help.
WINDOW_TOOLS = frozenset({"screen_capture", "video_capture", "user_mouse_input", "user_keyboard_input"})
SETTLE_SECONDS = 0.5
_cache = {}
_user = None


def user32():
    global _user
    if _user is None:
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL("user32", use_last_error=True)
        for name, args, result in (
            ("IsWindow", (wintypes.HWND,), wintypes.BOOL),
            ("IsIconic", (wintypes.HWND,), wintypes.BOOL),
            ("ShowWindow", (wintypes.HWND, ctypes.c_int), wintypes.BOOL),
            ("SetWindowPos", (wintypes.HWND, wintypes.HWND, *(ctypes.c_int,) * 4, wintypes.UINT), wintypes.BOOL),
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


def restore_behind(window):
    """Un-minimize window under the others, without activating it. Returns True when it was minimized."""
    user = user32()
    if not user.IsIconic(window):
        return False
    user.ShowWindow(window, 4)  # SW_SHOWNOACTIVATE
    user.SetWindowPos(window, 1, 0, 0, 0, 0, 0x13)  # HWND_BOTTOM; SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
    return True


def prepare_window(workbench, studio, name, enabled=True):
    """Before a capture or input call: a minimized Studio neither renders nor takes input, so restore it. Best effort."""
    if not enabled or name not in WINDOW_TOOLS or sys.platform != "win32" or not studio:
        return
    try:
        if restore_behind(find_window(workbench, studio)):
            time.sleep(SETTLE_SECONDS)
    except Exception:
        pass


class StudioRPC:
    """Wrap the bridge given to the Workbench: its own capture/input calls (playtests, contact sheets) are prepared too,
    and every path that starts or stops Play (playtests, scenarios, repro) respects the Play queue."""
    supports_read_retry = True

    def __init__(self, bridge, enabled=True):
        self.bridge, self.enabled, self.workbench = bridge, enabled, None

    def request(self, method, params, client_id=None, timeout=180, read_only=False, on_late=None):
        name = params.get("name") if method == "tools/call" else None
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name == "start_stop_play" and self.workbench is not None and arguments.get("studio_id"):
            self.workbench.play_queue.check(arguments["studio_id"])
        prepare_window(self.workbench, arguments.get("studio_id"), name, self.enabled)
        return self.bridge.request(method, params, client_id, timeout, read_only=read_only, on_late=on_late)
