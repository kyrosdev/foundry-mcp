"""Recover from avoidable native StudioMCP failures before they reach the agent.

- a read aimed at Edit by a tool that cannot use it while Play runs: rerun on Server, with a note.
- studio_id gone because Studio reopened the same place: switch to the new id, with a note.
- transient "Target is not reachable" on a read: retry after a short wait.
- huge text results: keep the head, save the whole text to a file the agent can read.
"""
import json
import os
import threading
import time
from pathlib import Path

EDIT_IN_PLAY = "Edit datamodel is not available in Play mode"
NOT_CONNECTED = "is not connected"
TRANSIENT = ("Target is not reachable", "No OnInvoke handler responded")
TRANSIENT_RETRIES = 2
TRANSIENT_WAIT = 1.0
MAX_TEXT = 60_000
HEAD_TEXT = 40_000
OUTPUT_FILES = 30
OUTPUT_AGE = 24 * 3600
KEEP_IDS = 7 * 24 * 3600


def result_text(result):
    if not isinstance(result, dict):
        return ""
    return "\n".join(block.get("text", "") for block in result.get("content", [])
                     if isinstance(block, dict) and block.get("type") == "text")


def with_note(result, note):
    content = [{"type": "text", "text": "[Foundry] " + note}] + list(result.get("content", []))
    return {**result, "content": content}


def place_key(row):
    """What stays the same when Studio reopens a place: its placeId, else its file or name."""
    if row.get("placeId"):
        return "place:" + str(row["placeId"])
    name = row.get("file") or row.get("name")
    return "file:" + name if name else None


class StudioIds:
    """Remember which place each studio_id showed, so a stale id can be matched to its reopened window.
    Shared through a small JSON file in the data directory: other Foundry sessions learn the same ids."""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / "studio_ids.json"
        self.lock = threading.Lock()

    def _load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def observe(self, listing):
        """listing: the parsed list_roblox_studios result, {"studios": [...]}."""
        rows = listing.get("studios") if isinstance(listing, dict) else None
        if not isinstance(rows, list):
            return []
        now = time.time()
        fresh = {row["id"]: place_key(row) for row in rows
                 if isinstance(row, dict) and isinstance(row.get("id"), str) and place_key(row)}
        with self.lock:
            stored = self._load()
            # Refresh "seen" at most hourly: every listing would otherwise rewrite the file.
            if all(isinstance(stored.get(i), dict) and stored[i].get("place") == key
                   and now - stored[i].get("seen", 0) < 3600 for i, key in fresh.items()):
                return rows
            # Several Foundry processes share the file: merge into what is on disk right now,
            # write a temp file of our own, and swap it in. A lost race only drops one refresh.
            known = {i: value for i, value in stored.items()
                     if isinstance(value, dict) and now - value.get("seen", 0) < KEEP_IDS}
            known.update({i: {"place": key, "seen": now} for i, key in fresh.items()})
            temporary = self.path.with_name(f"studio_ids.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                temporary.write_text(json.dumps(known), encoding="utf-8")
                temporary.replace(self.path)
            except OSError:
                try: temporary.unlink()
                except OSError: pass
        return rows

    def replacement(self, stale, rows):
        """The one live window showing the place the stale id showed, or None."""
        with self.lock:
            entry = self._load().get(stale)
        if not isinstance(entry, dict):
            return None
        rows = [row for row in rows if isinstance(row, dict)]
        if any(row.get("id") == stale for row in rows):
            return None  # still open: the error came from somewhere else, and a write must not run twice
        matches = [row["id"] for row in rows if place_key(row) == entry.get("place")]
        return matches[0] if len(matches) == 1 else None


def parse_listing(result):
    try:
        return json.loads(result_text(result))
    except ValueError:
        return None


class Guard:
    def __init__(self, data_dir, list_studios, sleep=time.sleep):
        self.ids = StudioIds(data_dir)
        self.list_studios = list_studios  # () -> list_roblox_studios result
        self.sleep = sleep
        self.outputs = Path(data_dir).resolve() / "outputs"

    def observe(self, result):
        listing = parse_listing(result)
        if listing is not None:
            self.ids.observe(listing)

    def call(self, send, params, read_only):
        """send(params) -> result dict (may raise). Returns the result after the recoveries above."""
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        notes = []
        attempt = 0
        rerouted = moved = False
        while True:
            try:
                result, error = send(params), None
            except Exception as raised:
                result, error = None, raised
            text = str(error) if error is not None else (result_text(result) if result.get("isError") else "")
            if not text:
                break
            # Reads only: Studio now runs execute_luau on Edit during Play, and moving a write would lose it.
            if (not rerouted and read_only and EDIT_IN_PLAY in text
                    and arguments.get("datamodel_type") == "Edit"):
                rerouted = True
                arguments = {**arguments, "datamodel_type": "Server"}
                params = {**params, "arguments": arguments}
                notes.append("This tool cannot read Edit during Play, so it read the Server DataModel instead.")
                continue
            if not moved and NOT_CONNECTED in text and arguments.get("studio_id"):
                moved = True
                stale = arguments["studio_id"]
                fresh = self.replace_id(stale)
                if fresh:
                    arguments = {**arguments, "studio_id": fresh}
                    params = {**params, "arguments": arguments}
                    notes.append(f"studio_id {stale} is closed; used {fresh}, the same place reopened. "
                                 "Use the new id from now on.")
                    continue
            if read_only and attempt < TRANSIENT_RETRIES and any(marker in text for marker in TRANSIENT):
                attempt += 1
                self.sleep(TRANSIENT_WAIT)
                continue
            break
        if error is not None:
            raise error
        for note in reversed(notes):
            result = with_note(result, note)
        return self.trim(result, name)

    def replace_id(self, stale):
        try:
            listing = parse_listing(self.list_studios())
        except Exception:
            return None
        if not listing:
            return None
        rows = self.ids.observe(listing)
        return self.ids.replacement(stale, rows)

    def prune(self, keep):
        """Saved outputs are only for the agent that just got cut: drop files over a day old, keep 30 at most."""
        try:
            files = sorted(self.outputs.glob("*.txt"), key=lambda file: file.stat().st_mtime, reverse=True)
        except OSError:
            return
        now = time.time()
        for index, file in enumerate(files):
            try:
                if file != keep and (index >= OUTPUT_FILES or now - file.stat().st_mtime > OUTPUT_AGE):
                    file.unlink()
            except OSError:
                pass

    def trim(self, result, name):
        text = result_text(result)
        if len(text) <= MAX_TEXT:
            return result
        try:
            self.outputs.mkdir(parents=True, exist_ok=True)
            path = self.outputs / f"{name or 'tool'}-{int(time.time() * 1000)}.txt"
            path.write_text(text, encoding="utf-8")
        except OSError:
            return result
        self.prune(keep=path)
        head = text[:HEAD_TEXT]
        lines = text.count("\n") + 1
        note = (f"\n\n[Foundry] Output cut at {len(head):,} of {len(text):,} characters ({lines:,} lines). "
                f"The whole text is in {path}: read it in parts instead of calling again.")
        content = [block for block in result.get("content", []) if not (isinstance(block, dict) and block.get("type") == "text")]
        # structuredContent may repeat the whole text: drop it, the file has everything.
        kept = {key: value for key, value in result.items() if key != "structuredContent"}
        return {**kept, "content": [{"type": "text", "text": head + note}] + content}
