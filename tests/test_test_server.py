import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "enhanced"))
import test_server
from workbench import Workbench

BASE = "/game-runtime/v1/universes/42/places/7"
JOB = "1b6fb0c1-002f"


class Roblox:
    """Scripted Open Cloud replies; records every request."""
    def __init__(self):
        self.sent, self.replies = [], []

    def rpc(self, method, params, **_):
        if params["name"] == "list_roblox_studios":
            row = {"id": "w", "persistedToCloud": True, "universeId": 42, "placeId": 7}
            return {"content": [{"type": "text", "text": json.dumps({"studios": [row, {"id": "local"}]})}]}
        arguments = params["arguments"]
        self.sent.append((arguments["method"], arguments["endpoint"], json.loads(arguments.get("body", "null")),
                          arguments["scopes"]))
        status, body = self.replies.pop(0)
        return {"isError": status >= 300,
                "content": [{"type": "text", "text": f"X https://apis.roblox.com -> {status} S\n\n{json.dumps(body)}"}]}


class TestServerTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.roblox = Roblox()
        self.wb = Workbench(self.roblox.rpc, folder, folder)
        self.enterContext(patch.object(test_server.time, "sleep"))

    def call(self, action, *replies, **args):
        self.roblox.sent.clear()
        self.roblox.replies = list(replies)
        result = self.wb.call("test_server", {"studio_id": "w", "action": action, **args})
        self.assertEqual(self.roblox.replies, [])
        return result

    def start(self, job=JOB):
        path = f"universes/42/places/7/versions/9/game-servers/{job}"
        return self.call("start", (201, {"path": path, "status": "PENDING"}), (200, {"status": "READY"}))

    def task(self, value, state="COMPLETE"):
        value = value if isinstance(value, str) else json.dumps(value)
        path = f"universes/42/places/7/game-servers/{JOB}/tasks/t1"
        return [(201, {"path": path, "state": "QUEUED"}), (200, {"path": path, "state": "PROCESSING"}),
                (200, {"path": path, "state": state, "output": {"results": [json.dumps(value)]}})]

    def test_start_waits_until_ready(self):
        result = self.start()
        self.assertEqual((result["server_id"], result["version"], result["ready"]), (JOB, 9, True))
        self.assertEqual(self.roblox.sent[0][:3], ("POST", BASE + "/game-servers", {"serverType": "TEAM_TEST"}))
        self.assertEqual(self.roblox.sent[1][:2], ("GET", f"{BASE}/game-servers/{JOB}"))

    def test_run_goes_through_the_unversioned_task_path_and_maps_errors(self):
        self.start()
        ok = json.dumps({"ok": True, "results": [5], "logs": ["olá"]})
        result = self.call("run", *self.task(ok), code='return 5 -- "ação"')
        self.assertEqual((result["results"], result["logs"], result["blocked"]), ([5], ["olá"], False))
        method, endpoint, body, scopes = self.roblox.sent[0]
        self.assertEqual((method, endpoint), ("POST", f"{BASE}/game-servers/{JOB}/tasks"))
        self.assertEqual((body["timeoutSeconds"], scopes), (25, ["universe.place.luau-execution-session:write"]))
        # The code travels as JSON inside a Luau string: decode both layers.
        first = body["script"].split("\n", 1)[0]
        payload = json.loads(json.loads(first[first.index("JSONDecode(") + 11:-1]))
        self.assertIn('return 5 -- "ação"', payload["source"])
        failed = json.dumps({"ok": False, "stage": "runtime", "error": "ServerScriptService.FoundryGameLuau_ab12:3: boom"})
        result = self.call("run", *self.task(failed), code="local a = 1\nerror('boom')")
        self.assertEqual((result["error"], result["blocked"]), ("snippet:2: boom", True))

    def test_only_this_sessions_servers_can_be_used(self):
        with self.assertRaisesRegex(ValueError, "Use action start"):
            self.call("run", code="return 1")
        self.start()
        with self.assertRaisesRegex(ValueError, "no such test server"):
            self.call("stop", server_id="someone-elses")
        with self.wb.store.connect() as db:
            db.execute("UPDATE test_servers SET owner='other'")
        with self.assertRaisesRegex(ValueError, "no such test server"):
            self.call("stop", server_id=JOB)
        self.assertEqual(self.roblox.sent, [])

    def test_closed_server_is_forgotten(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "test server is closed"):
            self.call("run", (404, {}), code="return 1")
        with self.assertRaisesRegex(ValueError, "Use action start"):
            self.call("run", code="return 1")

    def test_stopping_a_closed_server_succeeds(self):
        self.start("old"), self.start()
        self.assertTrue(self.call("stop", (404, {}))["stopped"])
        self.assertEqual(self.call("stop", (200, {}))["server_id"], "old")

    def test_server_id_finds_its_own_place(self):
        path = f"universes/42/places/8/versions/3/game-servers/{JOB}"
        self.call("start", (201, {"path": path, "status": "READY"}), place_id="8")
        self.assertTrue(self.call("stop", (200, {}), server_id=JOB)["stopped"])
        self.assertEqual(self.roblox.sent[0][1], f"/game-runtime/v1/universes/42/places/8/game-servers/{JOB}")

    def test_polling_outlasts_a_busy_rate_limit(self):
        self.start()
        posted, *polled = self.task(json.dumps({"ok": True, "results": [1], "logs": []}))
        self.assertTrue(self.call("run", posted, *[(429, {})] * 6, *polled, code="return 1")["ok"])
        with self.assertRaisesRegex(ValueError, "429"):
            self.call("run", *[(429, {})] * 4, code="return 1")

    def test_rate_limit_is_retried_and_script_errors_surface(self):
        self.start()
        result = self.call("output", (429, {}), *self.task({"total": 0, "messages": []}), level="error")
        self.assertEqual((result["server_id"], result["messages"]), (JOB, []))
        rejected = self.task("x", state="FAILED")
        rejected[-1][1]["error"] = {"code": "SCRIPT_ERROR", "message": "no"}
        with self.assertRaisesRegex(ValueError, "SCRIPT_ERROR"):
            self.call("output", *rejected)

    def test_list_hides_team_create_and_marks_own_servers(self):
        self.start()
        rows = [{"path": "a/game-servers/" + JOB, "serverType": "TEAM_TEST", "status": "READY", "placeVersion": 9},
                {"path": "a/game-servers/mate", "serverType": "TEAM_TEST", "status": "READY", "placeVersion": 8},
                {"path": "a/game-servers/edit", "serverType": "TEAM_CREATE", "status": "READY", "placeVersion": 0}]
        servers = self.call("list", (200, {"gameServers": rows}))["servers"]
        self.assertEqual([(row["server_id"], row["yours"]) for row in servers], [(JOB, True), ("mate", False)])

    def test_stop_forgets_the_server(self):
        self.start("old"), self.start()
        self.assertEqual(self.call("stop", (200, {}))["server_id"], JOB)
        self.assertEqual(self.call("stop", (200, {}))["server_id"], "old")

    def test_local_place_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "saved to Roblox"):
            self.wb.call("test_server", {"studio_id": "local", "action": "list"})


if __name__ == "__main__":
    unittest.main()
