import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import MagicMock

from test_workbench import ROOT
from game_tools import snippet_lines
from test_tools import TestTools, fnv, rojo_scripts


def text(value):
    return {"content": [{"type": "text", "text": json.dumps(value)}]}


class RojoMappingTests(TestCase):
    def test_maps_scripts_init_files_and_nested_projects(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "src" / "server" / "combat").mkdir(parents=True)
            (root / "src" / "server" / "main.server.luau").write_text("print(1)")
            (root / "src" / "server" / "combat" / "init.luau").write_text("return {}")
            (root / "src" / "server" / "combat" / "hit.luau").write_text("return 1")
            (root / "src" / "server" / "notes.md").write_text("ignored")
            package = root / "packages" / "lib"
            package.mkdir(parents=True)
            (package / "default.project.json").write_text(json.dumps({"tree": {"$path": "code"}}))
            (package / "code").mkdir()
            (package / "code" / "init.luau").write_text("return 'lib'")
            (root / "default.project.json").write_text(json.dumps({"tree": {
                "$className": "DataModel",
                "ServerScriptService": {"server": {"$path": "src/server"}},
                "ReplicatedStorage": {"lib": {"$path": {"optional": "packages/lib"}},
                                      "absent": {"$path": {"optional": "missing"}}},
            }}))
            mapping = {".".join(key): value.name for key, value in rojo_scripts(root / "default.project.json").items()}
        self.assertEqual(mapping, {
            "ServerScriptService.server.main": "main.server.luau",
            "ServerScriptService.server.combat": "init.luau",
            "ServerScriptService.server.combat.hit": "hit.luau",
            "ReplicatedStorage.lib": "init.luau",
        })

    def test_self_referencing_project_does_not_loop(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.luau").write_text("return 1")
            (root / "default.project.json").write_text(json.dumps({"tree": {"Here": {"$path": "."}}}))
            mapping = rojo_scripts(root / "default.project.json")
        self.assertIn(("Here", "a"), mapping)

    def test_fnv_matches_reference_for_text_and_bytes(self):
        self.assertEqual(fnv(""), 2166136261)
        self.assertEqual(fnv("a"), 0xE40C292C)
        self.assertEqual(fnv("ação"), fnv("ação".encode("utf-8")))


class TraceTests(TestCase):
    def test_trace_maps_errors_to_code_and_trigger_lines(self):
        wb = MagicMock()
        tools = TestTools(wb)
        wb.game.game_luau.return_value = {"ok": False, "error": "x"}
        tools.trace({"studio_id": "s", "code": "local a = 1\nreturn function() end", "trigger": "error('t')"})
        regions = wb.game.game_luau.call_args.kwargs["regions"]
        source = wb.game.game_luau.call_args.args[0]["code"].split("\n")
        code_first, _, _ = regions[0]
        trigger_first, _, label = regions[1]
        self.assertEqual(source[code_first - 1], "local a = 1")
        self.assertEqual(source[trigger_first - 1], "error('t')")
        self.assertEqual(label, "trigger")
        # Studio reports snippet line N as line N + 1.
        self.assertEqual(snippet_lines(f"X.FoundryGameLuau_ab:{trigger_first + 1}: t", regions), "trigger:1: t")

    def test_trigger_error_blocks_and_is_mapped(self):
        wb = MagicMock()
        tools = TestTools(wb)

        def run(args, regions):
            first = regions[1][0]
            return {"ok": True, "datamodel_type": "Client", "logs": [], "results": [{
                "frames": [], "total_frames": 10, "summary": {}, "trigger_fired": True,
                "trigger_error": f"Players.FoundryGameLuau_ab:{first + 1}: nope"}]}
        wb.game.game_luau.side_effect = run
        report = tools.trace({"studio_id": "s", "code": "return function() end", "trigger": "error('nope')"})
        self.assertTrue(report["blocked"])
        self.assertEqual(report["trigger_error"], "trigger:1: nope")


class AnimationTests(TestCase):
    def test_rig_is_restored_when_screenshot_fails(self):
        wb = MagicMock()
        tools = TestTools(wb)
        calls = []

        def execute(studio, model, payload, script, **_):
            calls.append(payload["mode"])
            if payload["mode"] == "read":
                return {"length": 1}
            if payload["mode"] == "pose":
                return {"time": 0.5, "center": [0, 0, 0], "look": [0, 0, -1], "size": 5}
            return {"restored": True}
        tools.execute = execute
        wb.rpc.return_value = {"isError": True, "content": [{"type": "text", "text": "capture failed"}]}
        report = tools.animation({"studio_id": "s", "asset_id": "1", "rig": ["Workspace", "Rig"], "times": [0.5]})
        self.assertEqual(calls, ["read", "pose", "restore"])
        self.assertEqual(report["poses"], [{"time": 0.5, "error": "screen_capture returned no image"}])

    def test_rig_is_restored_when_pose_fails(self):
        wb = MagicMock()
        tools = TestTools(wb)
        calls = []

        def execute(studio, model, payload, script, **_):
            calls.append(payload["mode"])
            if payload["mode"] == "pose":
                raise TimeoutError("Studio did not answer")
            return {"length": 1} if payload["mode"] == "read" else {"restored": False}
        tools.execute = execute
        with self.assertRaises(TimeoutError):
            tools.animation({"studio_id": "s", "asset_id": "1", "rig": ["Workspace", "Rig"], "times": [0]})
        self.assertEqual(calls, ["read", "pose", "restore"])


class PretestTests(TestCase):
    def test_advice_separates_changed_missing_and_packages(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "src").mkdir()
            (root / "src" / "a.luau").write_bytes(b"return 1\r\n")
            (root / "src" / "b.luau").write_text("return 2")
            (root / "src" / "c.luau").write_text("return 3")
            (root / "default.project.json").write_text(json.dumps({"tree": {"ReplicatedStorage": {"$path": "src"}}}))
            wb = MagicMock()
            wb.read_rpc.return_value = {"content": [{"type": "text", "text": "Current Studio Mode: Edit"}]}
            tools = TestTools(wb)
            replies = [
                [{"state": "ok", "hash": fnv("return 1\n")}, {"state": "missing"},
                 {"state": "not_script", "class": "Folder"}],
                {"packages": [{"path": "ReplicatedStorage.VFX", "differs": True, "changed": 2, "added": 0,
                               "removed": 0}], "total": 3},
            ]
            tools.execute = lambda *args, **kwargs: replies.pop(0)
            report = tools.pretest({"studio_id": "s", "project": str(root / "default.project.json")})
        self.assertEqual(report["rojo"]["matching"], 1)
        self.assertEqual(report["rojo"]["missing_count"], 1)
        self.assertEqual(report["rojo"]["not_script_count"], 1)
        self.assertIn("packages_truncated", report)
        self.assertTrue(any("not in Studio" in line for line in report["advice"]))
        self.assertTrue(any("ReplicatedStorage.VFX" in line for line in report["advice"]))

    def test_unreadable_studio_state_is_an_error_not_play(self):
        wb = MagicMock()
        wb.read_rpc.return_value = {"isError": True, "content": [{"type": "text", "text": "Studio closed"}]}
        with self.assertRaisesRegex(ValueError, "Studio state"):
            TestTools(wb).pretest({"studio_id": "s"})

    def test_auto_detect_prefers_the_project_whose_own_scripts_exist(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            for name in ("game", "other"):
                (workspace / name / "src").mkdir(parents=True)
                (workspace / name / "src" / f"{name}_main.luau").write_text("return 1")
                (workspace / name / "default.project.json").write_text(
                    json.dumps({"tree": {"ServerScriptService": {"$path": "src"}}}))
            wb = MagicMock()
            wb.workspace = workspace
            tools = TestTools(wb)

            def execute(studio, model, payload, script, **_):
                return [{"state": "ok" if "game_main" in path else "missing"} for path in payload["paths"]]
            tools.execute = execute
            file, how = tools.project_file("s", {}, "Edit")
        self.assertEqual(file.parent.name, "game")
        self.assertIn("auto-detected", how)


class PlaytestStepTests(TestCase):
    def test_game_luau_step_maps_ok_to_passed(self):
        from workbench import Workbench
        wb = Workbench.__new__(Workbench)
        wb.team = MagicMock()
        wb.store = MagicMock()
        wb.connection_id = "me"
        wb.identity = MagicMock()
        wb.identity.get.return_value = "me"
        wb.game = MagicMock()
        wb.game.game_luau.return_value = {"ok": False, "stage": "runtime", "error": "snippet:1: x"}
        result = wb.playtest({"studio_id": "s", "steps": [{"tool": "game_luau", "assert_code": "return false",
                                                           "wait_seconds": 1}]}, studio_locked=True)
        report = json.loads(result["content"][0]["text"])
        self.assertFalse(report["passed"])
        code = wb.game.game_luau.call_args.args[0]["code"]
        self.assertIn("local function check()\nreturn false\nend", code)
