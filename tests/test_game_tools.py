import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import MagicMock, patch

from test_workbench import ROOT
from game_tools import GameTools, normalize, snippet_lines


def text(value):
    return {"content": [{"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}]}


class GameToolsTests(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.wb = MagicMock()
        self.wb.store.file = Path(self.directory.name) / "workbench.sqlite3"
        self.tools = GameTools(self.wb)

    def tearDown(self):
        self.directory.cleanup()

    def test_snippet_lines_maps_wrapper_lines_to_caller_lines(self):
        error = "ServerScriptService.FoundryGameLuau_ab12cd:3: boom\nServerScriptService.FoundryGameLuau_ab12cd:40"
        self.assertEqual(snippet_lines(error, 4), "snippet:2: boom\nfoundry wrapper")

    def test_game_luau_wraps_code_and_reports_failure(self):
        reply = {"ok": False, "stage": "runtime", "error": "Workspace.FoundryGameLuau_aa:2: nope"}
        self.wb.rpc.return_value = text(reply)
        result = self.tools.game_luau({"studio_id": "s", "code": "error('nope')", "datamodel_type": "Client"})
        self.assertTrue(result["blocked"])
        self.assertEqual(result["error"], "snippet:1: nope")
        arguments = self.wb.rpc.call_args.args[1]["arguments"]
        self.assertEqual(arguments["datamodel_type"], "Client")
        # The snippet starts on line 2 of the injected source.
        payload = json.loads(json.loads(arguments["code"].split("JSONDecode(", 1)[1].split(")\n", 1)[0]))
        self.assertEqual(payload["source"].split("\n")[1], "error('nope')")

    def test_game_luau_explains_edit_mode(self):
        self.wb.rpc.return_value = {"isError": True, "content": [
            {"type": "text", "text": "Server datamodel is not available in Edit mode"}]}
        with self.assertRaisesRegex(ValueError, "Start Play"):
            self.tools.game_luau({"studio_id": "s", "code": "return 1"})

    def test_game_luau_rejects_edit_datamodel(self):
        with self.assertRaises(ValueError):
            self.tools.game_luau({"studio_id": "s", "code": "return 1", "datamodel_type": "Edit"})

    def test_build_transfers_chunks_and_search_matches_misspelling(self):
        rows = [[0, "ReplicatedStorage", "ReplicatedStorage", ""],
                [1, "vfx", "Folder", ""],
                [2, "byakugan", "Model", "@skill=2"],
                [3, "Swim", "Animation", "AnimationId=rbxassetid://5"],
                [3, "Controller", "AnimationController", ""]]
        self.wb.read_rpc.side_effect = [
            text({"token": "t", "count": 5, "place_id": 7, "name": "Place", "truncated": False}),
            text({"next": 3, "rows": rows[:2]}),
            text({"next": 6, "rows": rows[2:]}),
            text({"studios": [{"id": "s", "placeId": 7}]}),
        ]
        summary = self.tools.place_index({"action": "build", "studio_id": "s"})
        self.assertEqual(summary["instances"], 5)
        self.assertEqual(summary["key"], "7")
        found = self.tools.place_index({"action": "search", "place_id": "7", "query": "byakugen"})
        self.assertEqual(found["results"][0]["path"], ["ReplicatedStorage", "vfx", "byakugan"])
        by_class = self.tools.place_index({"action": "search", "place_id": "7", "class_name": "Animation"})
        self.assertEqual(by_class["results"][0]["class"], "Animation")
        by_id = self.tools.place_index({"action": "search", "place_id": "7", "query": "rbxassetid 5"})
        self.assertEqual(by_id["results"][0]["path"][-1], "Swim")
        self.assertEqual(self.tools.place_index({"action": "list"})["indexes"][0]["key"], "7")

    def test_play_build_is_kept_apart_and_used_as_fallback(self):
        rows = [[0, "Workspace", "Workspace", ""], [1, "Ghost", "Part", ""]]
        self.wb.read_rpc.side_effect = [
            ValueError("Edit datamodel is not available in Play mode"),
            text({"token": "t", "count": 2, "place_id": 9, "name": "P", "truncated": False}),
            text({"next": 3, "rows": rows}),
            text({"studios": [{"id": "s", "placeId": 9}]}),
        ]
        summary = self.tools.place_index({"action": "build", "studio_id": "s"})
        self.assertEqual(summary["key"], "9-play")
        self.assertEqual(self.wb.read_rpc.call_args_list[1].args[1]["arguments"]["datamodel_type"], "Server")
        found = self.tools.place_index({"action": "search", "place_id": "9", "query": "ghost"})
        self.assertEqual(found["results"][0]["path"], ["Workspace", "Ghost"])

    def test_capture_sheet_stops_recording_when_trigger_raises(self):
        self.wb.read_rpc.return_value = text("Current Studio Mode: Play")
        self.wb.rpc.return_value = text("Success")
        with patch("game_tools.find_ffmpeg", return_value="ffmpeg"), patch("game_tools.time.sleep"), \
                patch.object(self.tools, "game_luau", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                self.tools.capture_sheet({"studio_id": "s", "trigger": "return 1"})
        stop = self.wb.rpc.call_args_list[-1].args[1]
        self.assertEqual(stop["name"], "video_capture")
        self.assertFalse(stop["arguments"]["is_start"])

    def test_search_without_saved_index_asks_for_build(self):
        with self.assertRaisesRegex(ValueError, "run build"):
            self.tools.place_index({"action": "search", "place_id": "404", "query": "x"})

    def test_normalize_keeps_non_latin_letters(self):
        self.assertEqual(normalize("Sharin-agn_2"), "sharinagn2")
        self.assertEqual(normalize("写輪眼 Eye"), "写輪眼eye")
