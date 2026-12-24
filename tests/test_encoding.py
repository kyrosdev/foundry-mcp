"""Accents in tool arguments reach Studio and come back intact through the real stdio server."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = """import sys, json
for line in sys.stdin.buffer:
    message = json.loads(line)
    if "id" not in message: continue
    result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}}
    if message["method"] == "tools/call":
        result = {"content": [{"type": "text", "text": json.dumps(message["params"]["arguments"].get("code"))}]}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


class EncodingTests(unittest.TestCase):
    def test_raw_utf8_arguments_survive(self):
        code = 'return "ú número Á 日本"'
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "upstream.py"
            fake.write_text(UPSTREAM, encoding="utf-8")
            requests = [
                {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                               "clientInfo": {"name": "t", "version": "1"}}},
                {"id": 2, "method": "tools/call", "params": {"name": "execute_luau", "arguments": {"code": code}}}]
            data = "".join(json.dumps({"jsonrpc": "2.0", **request}, ensure_ascii=False) + "\n" for request in requests)
            child = subprocess.run([sys.executable, str(ROOT / "enhanced/server.py"), "--data-dir", str(Path(folder) / "data"),
                                    "--no-monitor", "--upstream", sys.executable, str(fake)],
                                   input=data.encode("utf-8"), capture_output=True, timeout=30)
            replies = {reply.get("id"): reply for reply in map(json.loads, child.stdout.splitlines())}
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"]), code)


if __name__ == "__main__":
    unittest.main()
