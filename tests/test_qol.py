from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "enhanced"))
from transport import Bridge
from workbench import Workbench
import studio_window

# Replies to each request after the delay given in params.delay (seconds).
SLOW_CHILD = r"""
import json, sys, threading, time
def answer(message):
    time.sleep(message["params"].get("delay", 0))
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"ok": True}}) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    threading.Thread(target=answer, args=(json.loads(line),)).start()
"""


class LateReplyTests(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen([sys.executable, "-c", SLOW_CHILD], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1)
        self.bridge = Bridge(self.child, lambda message: self.fail(f"leaked {message}"))

    def tearDown(self):
        self.child.stdin.close()
        self.child.wait(timeout=5)

    def test_late_reply_runs_callback_once(self):
        arrived = threading.Event()
        replies = []
        def late(reply):
            replies.append(reply)
            arrived.set()
        with self.assertRaises(TimeoutError):
            self.bridge.request("slow", {"delay": 0.6}, timeout=0.1, on_late=late)
        self.assertTrue(arrived.wait(5))
        self.assertEqual(replies[0]["result"], {"ok": True})
        self.assertEqual(self.bridge.pending, {})

    def test_reply_in_time_skips_callback(self):
        late = []
        self.assertEqual(self.bridge.request("fast", {"delay": 0}, timeout=5, on_late=late.append), {"ok": True})
        self.assertEqual(late, [])

    def test_timeout_without_callback_drops_late_reply(self):
        with self.assertRaises(TimeoutError):
            self.bridge.request("slow", {"delay": 0.3}, timeout=0.05)
        self.assertEqual(self.bridge.pending, {})
        self.assertEqual(self.bridge.request("after", {"delay": 0.4}, timeout=5), {"ok": True})


class WorkbenchQolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.wb = Workbench(lambda method, params: {"content": []}, self.root / "data", self.root, "Claude Code")
        self.other = Workbench(lambda method, params: {"content": []}, self.root / "data", self.root, "Codex")

    def tearDown(self):
        self.temp.cleanup()

    def test_lock_error_names_holder_time_and_fix(self):
        self.other.store.acquire("studio:abc", self.other.owner, ttl=300)
        with self.assertRaises(ValueError) as caught:
            self.wb.store.acquire("studio:abc", self.wb.owner)
        message = str(caught.exception)
        self.assertIn("Codex (session " + self.other.owner[:8] + ")", message)
        self.assertRegex(message, r"for (29\d|300) more s")
        self.assertIn('extra_lock {"studio_id": "abc", "action": "release", "force": true}', message)

    def test_own_lock_error_says_this_session(self):
        self.wb.store.acquire("studio:abc", self.wb.owner)
        with self.assertRaises(ValueError) as caught:
            self.wb.store.acquire("studio:abc", self.wb.owner)
        self.assertIn("this session", str(caught.exception))
        self.assertNotIn("force", str(caught.exception))

    def test_overlapping_script_lock_names_holder(self):
        self.other.store.acquire('script:abc:["A"]', self.other.owner)
        with self.assertRaises(ValueError) as caught:
            self.wb.store.acquire('script:abc:["A", "B"]', self.wb.owner)
        self.assertIn("Codex", str(caught.exception))

    def test_play_queue_turns(self):
        self.wb.play_queue.check("abc")  # empty queue blocks nobody
        first = self.other.call("play_queue", {"studio_id": "abc", "action": "join", "note": "testing burn"})
        self.assertEqual(first["your_position"], 1)
        second = self.wb.call("play_queue", {"studio_id": "abc", "action": "join"})
        self.assertEqual(second["your_position"], 2)
        self.assertEqual(second["holder"]["label"], "Codex")
        with self.assertRaises(ValueError) as caught:
            self.wb.play_queue.check("abc")
        self.assertIn("reserved by Codex", str(caught.exception))
        self.assertIn("testing burn", str(caught.exception))
        self.other.play_queue.check("abc")  # the holder may start and stop Play
        with self.assertRaises(ValueError):
            self.wb.playtest({"studio_id": "abc", "steps": [{"tool": "start_stop_play", "arguments": {"is_start": True}}]})
        self.other.call("play_queue", {"studio_id": "abc", "action": "leave"})
        self.assertEqual(self.wb.call("play_queue", {"studio_id": "abc", "action": "status"})["your_position"], 1)
        self.wb.play_queue.check("abc")

    def test_play_queue_force_and_close(self):
        self.other.call("play_queue", {"studio_id": "abc", "action": "join"})
        result = self.wb.call("play_queue", {"studio_id": "abc", "action": "leave", "force": True})
        self.assertTrue(result["left"])
        self.assertIsNone(result["holder"])
        self.other.call("play_queue", {"studio_id": "abc", "action": "join"})
        self.other.close()
        self.wb.play_queue.check("abc")

    def test_play_queue_expiry(self):
        self.other.call("play_queue", {"studio_id": "abc", "action": "join", "ttl": 60})
        with self.wb.store.connect() as db:
            db.execute("UPDATE play_queue SET expires=0")
        self.wb.play_queue.check("abc")


class FocusTests(unittest.TestCase):
    def setUp(self):
        self.saved = {name: getattr(studio_window, name) for name in
                      ("focused", "user32", "find_window", "bring_to_front", "RESTORE_DELAY", "SETTLE_SECONDS")}
        studio_window._focus.update(depth=0, previous=None, window=None, pinned=False, timer=None)

    def tearDown(self):
        timer = studio_window._focus["timer"]
        if timer: timer.cancel()
        for name, value in self.saved.items(): setattr(studio_window, name, value)
        studio_window._focus.update(depth=0, previous=None, window=None, pinned=False, timer=None)

    def fake_desktop(self, foreground):
        state = {"foreground": foreground, "moves": []}
        class User:
            def GetForegroundWindow(self): return state["foreground"]
            def IsWindow(self, window): return True
        def bring(window):
            state["moves"].append(window)
            state["foreground"] = window
            return True
        studio_window.user32 = lambda: User()
        studio_window.find_window = lambda workbench, studio: 100
        studio_window.bring_to_front = bring
        studio_window.SETTLE_SECONDS = 0
        studio_window.RESTORE_DELAY = 0.2
        return state

    def test_wrapper_focuses_only_capture_and_input(self):
        seen = []
        @contextmanager
        def fake_focused(workbench, studio, enabled=True, pin=None):
            seen.append((studio, enabled, pin))
            yield None
        class FakeBridge:
            def request(self, method, params, client_id=None, timeout=180, read_only=False, on_late=None):
                return {"method": method}
        studio_window.focused = fake_focused
        rpc = studio_window.StudioRPC(FakeBridge())
        rpc.request("tools/call", {"name": "screen_capture", "arguments": {"studio_id": "abc"}})
        rpc.request("tools/call", {"name": "execute_luau", "arguments": {"studio_id": "abc"}})
        rpc.request("tools/call", {"name": "video_capture", "arguments": {"studio_id": "abc", "is_start": True}})
        rpc.request("tools/call", {"name": "video_capture", "arguments": {"studio_id": "abc", "is_start": False}})
        studio_window.StudioRPC(FakeBridge(), enabled=False).request(
            "tools/call", {"name": "user_mouse_input", "arguments": {"studio_id": "abc"}})
        self.assertEqual(seen, [("abc", True, None), ("abc", False, None), ("abc", True, True),
                                ("abc", True, False), ("abc", False, None)])

    def test_consecutive_calls_keep_focus_and_restore_once(self):
        desktop = self.fake_desktop(foreground=7)
        for _ in range(3):
            with studio_window.focused(None, "abc"):
                self.assertEqual(desktop["foreground"], 100)
        self.assertEqual(desktop["moves"], [100])  # no hand-back between the calls
        time.sleep(0.5)
        self.assertEqual(desktop["moves"], [100, 7])

    def test_pinned_recording_keeps_focus_until_stop(self):
        desktop = self.fake_desktop(foreground=7)
        with studio_window.focused(None, "abc", pin=True): pass
        time.sleep(0.4)
        self.assertEqual(desktop["foreground"], 100)
        with studio_window.focused(None, "abc", pin=False): pass
        time.sleep(0.5)
        self.assertEqual(desktop["foreground"], 7)

    def test_user_clicking_elsewhere_is_left_alone(self):
        desktop = self.fake_desktop(foreground=7)
        with studio_window.focused(None, "abc"): pass
        desktop["foreground"] = 55
        time.sleep(0.5)
        self.assertEqual(desktop["moves"], [100])

    def test_focus_never_breaks_the_call(self):
        class Broken:
            def read_rpc(self, *args, **kwargs):
                raise ConnectionError("no Studio")
        studio_window._cache.clear()
        studio_window.find_window = self.saved["find_window"]
        with studio_window.focused(Broken(), "abc", True) as window:
            self.assertIsNone(window)
        self.assertEqual(studio_window._focus["depth"], 0)

    def test_wrapper_enforces_play_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            holder = Workbench(lambda method, params: {"content": []}, Path(folder) / "data", Path(folder), "Codex")
            class FakeBridge:
                def request(self, *args, **kwargs): return {}
            rpc = studio_window.StudioRPC(FakeBridge(), enabled=False)
            rpc.workbench = Workbench(rpc.request, Path(folder) / "data", Path(folder), "Claude Code")
            holder.call("play_queue", {"studio_id": "abc", "action": "join"})
            with self.assertRaises(ValueError):
                rpc.request("tools/call", {"name": "start_stop_play", "arguments": {"studio_id": "abc", "is_start": False}})
            self.assertEqual(rpc.request("tools/call", {"name": "get_studio_state", "arguments": {"studio_id": "abc"}}), {})


class ReleaseScriptTests(unittest.TestCase):
    def test_bump_updates_every_version_reference(self):
        spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "release.py")
        release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release)
        with tempfile.TemporaryDirectory() as folder:
            tree = Path(folder)
            (tree / "enhanced/bootstrap").mkdir(parents=True)
            (tree / "enhanced/version.py").write_text('VERSION = "1.2.3"\n')
            (tree / "enhanced/bootstrap/Cargo.toml").write_text('[package]\nname = "foundry-bootstrap"\nversion = "1.2.3"\n\n[dependencies]\nserde = { version = "1.0" }\n')
            (tree / "enhanced/bootstrap/Cargo.lock").write_text('[[package]]\nname = "anyhow"\nversion = "1.2.3"\n\n[[package]]\nname = "foundry-bootstrap"\nversion = "1.2.3"\n')
            (tree / "README.md").write_text("Download Foundry-MCP-1.2.3-windows-x64.zip from the [v1.2.3 release](../../releases/tag/v1.2.3).\n")
            release.bump(tree, "1.2.3", "1.2.4")
            self.assertEqual((tree / "enhanced/version.py").read_text(), 'VERSION = "1.2.4"\n')
            self.assertIn('version = "1.2.4"', (tree / "enhanced/bootstrap/Cargo.toml").read_text())
            self.assertIn('version = "1.0"', (tree / "enhanced/bootstrap/Cargo.toml").read_text())
            lock = (tree / "enhanced/bootstrap/Cargo.lock").read_text()
            self.assertIn('name = "anyhow"\nversion = "1.2.3"', lock)
            self.assertIn('name = "foundry-bootstrap"\nversion = "1.2.4"', lock)
            self.assertNotIn("1.2.3", (tree / "README.md").read_text())


if __name__ == "__main__":
    unittest.main()
