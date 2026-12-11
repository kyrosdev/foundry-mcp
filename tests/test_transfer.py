import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "enhanced"))
from workbench import Workbench


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.encoded = "QUJD" * 50000  # 200,000 base64 characters: three chunks
        self.calls = []
        self.conflicts = []
        self.place_error = None

        def rpc(method, params, **options):
            code = params["arguments"]["code"]
            payload = json.loads(json.loads(code.splitlines()[0].split("JSONDecode(", 1)[1][:-1]))
            self.calls.append((params["arguments"]["studio_id"], payload["phase"], code))
            if payload["phase"] == "capture":
                result = {"game_id": 1, "names": ["Model"], "parents": [["Workspace"]], "instances": 3,
                          "report": {"broken_references": [], "broken_reference_count": 0}}
                if payload["serialize"]:
                    result.update(token="t", bytes=150000, length=len(self.encoded))
            elif payload["phase"] == "chunk":
                block = self.encoded[payload["offset"]:payload["offset"] + 96000]
                result = {"block": block, "next_offset": payload["offset"] + len(block),
                          "done": payload["offset"] + len(block) >= len(self.encoded)}
            elif payload["phase"] == "check":
                result = {"game_id": 2, "conflicts": self.conflicts}
            elif self.place_error:
                return {"isError": True, "content": [{"type": "text", "text": self.place_error}]}
            else:
                result = {"game_id": 2, "conflicts": [], "replaced": 0,
                          "placed": [{"path": payload["parents"][0] + ["Model"], "class": "Model"}]}
            return {"content": [{"type": "text", "text": json.dumps(result)}]}

        self.wb = Workbench(rpc, self.root / "data", self.root / "project")
        self.wb.auto_bind_projects = False

    def tearDown(self):
        self.temp.cleanup()

    def test_transfer_reads_chunks_and_writes_target_once(self):
        result = self.wb.call("transfer", {"studio_id": "a", "target_studio_id": "b", "paths": [["Workspace", "Model"]]})
        phases = [(studio, phase) for studio, phase, _ in self.calls]
        self.assertEqual(phases, [("a", "capture"), ("b", "check"), ("a", "chunk"), ("a", "chunk"), ("a", "chunk"),
                                  ("b", "place")])
        self.assertIn('local data = "' + self.encoded + '"', self.calls[-1][2])
        self.assertEqual(result["placed"][0]["path"], ["Workspace", "Model"])
        self.assertFalse(result["same_experience"])

    def test_conflict_fail_stops_before_reading_the_model(self):
        self.conflicts = [{"parent": ["Workspace"], "name": "Model"}]
        with self.assertRaises(ValueError):
            self.wb.call("transfer", {"studio_id": "a", "target_studio_id": "b", "paths": [["Workspace", "Model"]]})
        # One chunk call at the end offset only discards the captured data.
        self.assertEqual([phase for _, phase, _ in self.calls], ["capture", "check", "chunk"])

    def test_clean_place_error_is_journaled_as_failed(self):
        self.place_error = "Model root order changed during transfer"
        with self.assertRaises(ValueError):
            self.wb.call("transfer", {"studio_id": "a", "target_studio_id": "b", "paths": [["Workspace", "Model"]]})
        with self.wb.store.connect() as db:
            states = [row["state"] for row in db.execute("SELECT state FROM operations WHERE kind='transfer'")]
        self.assertEqual(states, ["failed"])

    def test_replace_in_one_window_is_rejected(self):
        with self.assertRaises(ValueError):
            self.wb.call("transfer", {"studio_id": "a", "target_studio_id": "a", "conflict": "replace",
                                      "paths": [["Workspace", "Model"]]})
        self.assertEqual(self.calls, [])

    def test_dry_run_never_places(self):
        result = self.wb.call("transfer", {"studio_id": "a", "target_studio_id": "b", "dry_run": True,
                                           "paths": [["Workspace", "Model"]], "parent": ["ServerStorage"]})
        self.assertEqual([phase for _, phase, _ in self.calls], ["capture", "check"])
        self.assertTrue(result["dry_run"])

    def test_rejects_overlapping_roots_and_bad_conflict(self):
        with self.assertRaises(ValueError):
            self.wb.call("transfer", {"studio_id": "a", "target_studio_id": "b",
                                      "paths": [["Workspace"], ["Workspace", "Model"]]})
        with self.assertRaises(ValueError):
            self.wb.call("transfer", {"studio_id": "a", "target_studio_id": "b", "conflict": "merge",
                                      "paths": [["Workspace", "Model"]]})
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
