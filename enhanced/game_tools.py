"""Tools that work inside the running game: game-context Luau, motion contact sheets
and a cached, fuzzy index of a place. Universal: no code is needed in the game."""
import base64
import bisect
import difflib
import glob
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

from team import integer

ROOT = Path(__file__).resolve().parent

# Line 1 of the injected script. Keeping it on one line means a snippet's line N
# is Studio's line N + 1; snippet_lines() maps errors back.
_HEADER = (
    # Marks that compilation succeeded: later errors naming this script are runtime ones.
    'script:SetAttribute("FoundryStarted",true) '
    'local __HS,__clock,__logs=game:GetService("HttpService"),os.clock,{} '
    'local __started_ms=0 local __print,__warn=print,warn '
    'local function __join(...) local n=select("#",...) local t=table.create(n) '
    'for i=1,n do t[i]=tostring((select(i,...))) end return table.concat(t," ") end '
    'local function print(...) if #__logs<200 then table.insert(__logs,__join(...)) end __print(...) end '
    'local function warn(...) if #__logs<200 then table.insert(__logs,"[warn] "..__join(...)) end __warn(...) end '
    'local function __snippet(...)'
)

_TRAILER = r'''
end
local function __encode(value, depth, seen)
	local kind = typeof(value)
	if kind == "nil" or kind == "boolean" or kind == "string" then return value end
	if kind == "number" then
		if value ~= value or value == math.huge or value == -math.huge then return tostring(value) end
		return value
	end
	if kind == "Instance" then return { __instance = value:GetFullName(), class = value.ClassName } end
	if kind == "Vector3" then return { __type = kind, x = value.X, y = value.Y, z = value.Z } end
	if kind == "Vector2" then return { __type = kind, x = value.X, y = value.Y } end
	if kind == "CFrame" then
		local p = value.Position
		local rx, ry, rz = value:ToOrientation()
		return { __type = kind, x = p.X, y = p.Y, z = p.Z,
			rx = math.deg(rx), ry = math.deg(ry), rz = math.deg(rz) }
	end
	if kind == "Color3" then return { __type = kind, r = value.R, g = value.G, b = value.B } end
	if kind ~= "table" then return { __type = kind, value = tostring(value) } end
	if seen[value] then return "<cycle>" end
	if depth >= 6 then return "<depth limit>" end
	seen[value] = true
	-- JSONEncode accepts only pure 1..n arrays or string-keyed maps.
	local size, total = #value, 0
	for _ in value do total += 1 end
	local out = {}
	if total == size then
		for i = 1, math.min(size, 200) do out[i] = __encode(value[i], depth + 1, seen) end
		if size > 200 then out = { __truncated = true, count = size, first_200 = out } end
	else
		local count = 0
		for key, item in value do
			count += 1
			if count > 200 then out.__truncated = true out.__count = total break end
			out[tostring(key)] = __encode(item, depth + 1, seen)
		end
	end
	seen[value] = nil
	return out
end
local __begin = __clock()
__started_ms = DateTime.now().UnixTimestampMillis
local __result = table.pack(xpcall(__snippet, debug.traceback))
local __out
if __result[1] then
	local values = {}
	for i = 2, __result.n do
		local item = __result[i]
		values[i - 1] = if item == nil then { __type = "nil" } else __encode(item, 0, {})
	end
	__out = { ok = true, results = values, result_count = __result.n - 1 }
else
	__out = { ok = false, stage = "runtime", error = tostring(__result[2]) }
end
__out.logs = __logs
__out.started_ms = __started_ms
__out.elapsed_ms = math.floor((__clock() - __begin) * 1000)
local encoded, json = pcall(__HS.JSONEncode, __HS, __out)
-- Studio cuts tool replies at 100k characters.
if not encoded or #json > 90000 then
	json = __HS:JSONEncode({ ok = false, stage = "encode", started_ms = __started_ms,
		error = if encoded then "Result exceeds 90 KB; return less data" else tostring(json) })
end
script:WaitForChild("FoundryResult").Value = json
'''


def schema(tool):
    string = {"type": "string"}
    model = {"enum": ["Server", "Client"], "default": "Server"}
    return [
        tool("game_luau",
             "Run Luau INSIDE the running game (Play), as a temporary Script or LocalScript. Unlike execute_luau, "
             "require() returns the same module tables the game's own scripts use, so you can call game systems, "
             "fire signals and read live state. Returns values, captured print/warn and timing. Needs no code in the game.",
             {"studio_id": string, "datamodel_type": model, "code": string,
              "timeout": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10}},
             ("studio_id", "code")),
        tool("capture_sheet",
             "Record the viewport during Play, optionally run a trigger snippet inside the game (like game_luau), "
             "and return one contact-sheet image of evenly spaced frames from `before` seconds before the trigger to "
             "`after` seconds after it, with each frame's time relative to the trigger. Needs FFmpeg.",
             {"studio_id": string, "trigger": string,
              "trigger_datamodel": {"enum": ["Client", "Server"], "default": "Client"},
              "before": {"type": "number", "minimum": 0, "maximum": 5, "default": 0.3},
              "after": {"type": "number", "minimum": 0.2, "maximum": 10, "default": 2},
              "frames": {"type": "integer", "minimum": 2, "maximum": 36, "default": 12},
              "columns": {"type": "integer", "minimum": 1, "maximum": 8, "default": 4},
              "frame_width": {"type": "integer", "minimum": 160, "maximum": 960, "default": 400}},
             ("studio_id",)),
        tool("place_index",
             "Fuzzy search a place's whole hierarchy: every instance under the game services, with asset ids, short "
             "texts and attributes. `build` indexes an open Studio window and saves it, so `search` still works after "
             "that place is closed. Matches misspellings and parts of names. `list` shows saved indexes.",
             {"action": {"enum": ["build", "search", "list"]}, "studio_id": string, "place_id": string,
              "query": string, "class_name": string, "refresh": {"type": "boolean", "default": False},
              "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40},
              "max_instances": {"type": "integer", "minimum": 1000, "maximum": 400000, "default": 200000}},
             ("action",), destructive=False),
    ]


def number(value, low, high, name):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return float(value)


def snippet_lines(error, regions):
    """Rewrite `...FoundryGameLuau_<token>:N` to the caller's own line numbers.
    `regions` is a line count, or (first snippet line, line count, label) tuples."""
    if isinstance(regions, int):
        regions = [(1, regions, "snippet")]

    def replace(match):
        line = int(match.group(1)) - 1
        for first, count, label in regions:
            if first <= line < first + count:
                return f"{label}:{line - first + 1}"
        return "foundry wrapper"
    return re.sub(r"[\w.]*FoundryGameLuau_[0-9a-f]+:(\d+)", replace, error)


def snippet_payload(code, timeout):
    """Arguments for game_luau.luau: the caller's code wrapped to encode results and capture prints."""
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > 100_000:
        raise ValueError("code must be 1 byte to 100 KB of Luau")
    return {"token": uuid.uuid4().hex[:12], "timeout": timeout, "source": _HEADER + "\n" + code + _TRAILER}


def read_snippet(text, code, regions=None):
    """Parse game_luau.luau's reply, with error lines mapped back to the caller's code."""
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        raise ValueError("Unexpected reply: " + str(text)[:500])
    if isinstance(value.get("error"), str):
        value["error"] = snippet_lines(value["error"], regions or code.count("\n") + 1)
    value["blocked"] = not value.get("ok")
    return value


def normalize(text):
    # Keeps letters of any script, so non-Latin names stay searchable.
    return re.sub(r"[\W_]+", "", text.casefold())


def find_ffmpeg():
    found = shutil.which("ffmpeg")
    if found:
        return found
    # Windows installs made after the client started are not on its PATH yet.
    local = os.environ.get("LOCALAPPDATA")
    if local:
        matches = sorted(glob.glob(os.path.join(
            local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin", "ffmpeg.exe")))
        if matches:
            return matches[-1]
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def similarity(query, name):
    """Best ratio between the query and the name or any query-sized window of it."""
    letters = set(query)
    # Cheap filter: a misspelling still shares most of the query's letters.
    if len(letters & set(name)) < 0.6 * len(letters):
        return 0.0
    best = difflib.SequenceMatcher(None, query, name).ratio()
    size = len(query)
    if len(name) > size + 1 and size >= 4:
        for start in range(len(name) - size + 1):
            matcher = difflib.SequenceMatcher(None, query, name[start:start + size])
            if matcher.quick_ratio() > best:
                best = max(best, matcher.ratio())
    return best


def score(query, tokens, name, norm_path, norm_extra, norm_class, fuzzy):
    """Return (score, reason) for one indexed instance, or None. `fuzzy` caches by name."""
    if not name:
        return None
    if name == query:
        return 100, "name"
    if len(query) >= 3 and query in name:
        return 85, "name contains"
    if len(name) >= 4 and name in query:
        return 70, "name inside query"
    if len(query) >= 3 and query in norm_path:
        return 60, "path contains"
    if len(query) >= 3 and query in norm_extra:
        return 55, "property or attribute"
    if len(tokens) > 1 and all(token in norm_path or token in norm_class or token in norm_extra
                               for token in tokens):
        return 50, "all words"
    # Misspellings. Many instances share names (Part, Handle), so compare each name once.
    best = fuzzy.get(name)
    if best is None:
        best = fuzzy[name] = similarity(query, name)
    if best >= 0.75:
        return round(20 + best * 25), f"similar ({best:.2f})"
    return None


class GameTools:
    def __init__(self, wb):
        self.wb = wb
        self.cache = {}  # index file -> (mtime, index, prepared search columns)

    @property
    def data_dir(self):
        return Path(self.wb.store.file).parent

    def call(self, name, args):
        if name == "game_luau":
            return self.game_luau(args)
        if name == "capture_sheet":
            return self.capture_sheet(args)
        if name == "place_index":
            return self.place_index(args)
        raise ValueError("Unknown game tool")

    def execute(self, studio, model, payload, script, readonly=False, timeout=None):
        raw = json.dumps(payload, ensure_ascii=True, allow_nan=False)
        code = 'local payload=game:GetService("HttpService"):JSONDecode(' + json.dumps(raw) + ')\n'
        code += (ROOT / script).read_text(encoding="utf-8")
        rpc = self.wb.read_rpc if readonly else self.wb.rpc
        request = {"name": "execute_luau", "arguments": {"studio_id": studio, "datamodel_type": model, "code": code}}
        options = {"timeout": timeout} if timeout is not None else {}
        for attempt in range(3):
            result = rpc("tools/call", request, **options)
            text = "\n".join(block.get("text", "") for block in result.get("content", []) if block.get("type") == "text")
            # Studio briefly drops a DataModel target (window in background, Play
            # transition). Only reads are retried: a write may already have run.
            if not (readonly and result.get("isError") and "Target is not reachable" in text) or attempt == 2:
                break
            time.sleep(1)
        if result.get("isError"):
            if "not available in Edit mode" in text:
                raise ValueError("The game is not running. Start Play first (start_stop_play).")
            raise ValueError(text or "Studio rejected the request")
        return text

    # ----- game_luau -----

    def game_luau(self, args, studio_locked=False, regions=None):
        studio = args["studio_id"]
        model = args.get("datamodel_type", "Server")
        if model not in ("Server", "Client"):
            raise ValueError("datamodel_type must be Server or Client")
        code = args["code"]
        timeout = integer(args.get("timeout", 10), 1, 30, "timeout")
        payload = snippet_payload(code, timeout)
        self.wb.team.authorize_studio_action(studio)

        def run():
            text = self.execute(studio, model, payload, "game_luau.luau", timeout=timeout + 15)
            return {**read_snippet(text, code, regions), "datamodel_type": model}

        if studio_locked:
            return run()
        with self.wb.store.lease("studio:" + studio, self.wb.owner):
            return run()

    # ----- capture_sheet -----

    def capture_sheet(self, args):
        studio = args["studio_id"]
        before = number(args.get("before", 0.3), 0, 5, "before")
        after = number(args.get("after", 2), 0.2, 10, "after")
        count = integer(args.get("frames", 12), 2, 36, "frames")
        columns = integer(args.get("columns", 4), 1, 8, "columns")
        width = integer(args.get("frame_width", 400), 160, 960, "frame_width")
        trigger = args.get("trigger")
        if trigger is not None and (not isinstance(trigger, str) or not trigger.strip()):
            raise ValueError("trigger must be Luau source")
        trigger_model = args.get("trigger_datamodel", "Client")
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise ValueError("FFmpeg not found. Install it (winget install Gyan.FFmpeg) or put ffmpeg on PATH.")
        self.wb.team.authorize_studio_action(studio)
        width = min(width, 2400 // columns)  # keep the returned image a sane size
        warnings = []
        with self.wb.store.lease("studio:" + studio, self.wb.owner):
            state = self.wb.read_rpc("tools/call", {"name": "get_studio_state", "arguments": {"studio_id": studio}})
            state_text = "\n".join(b.get("text", "") for b in state.get("content", []) if b.get("type") == "text")
            if state.get("isError") or "Current Studio Mode: Edit" in state_text:
                raise ValueError("The game is not running. Start Play first (start_stop_play).")
            started = self.wb.rpc("tools/call", {"name": "video_capture", "arguments": {
                "studio_id": studio, "datamodel_type": "Client", "is_start": True}})
            if started.get("isError"):
                raise ValueError("Could not start the recording: " + json.dumps(started.get("content")))
            trigger_result = None
            try:
                time.sleep(before + 0.3)
                if trigger:
                    trigger_result = self.game_luau({"studio_id": studio, "datamodel_type": trigger_model,
                                                     "code": trigger, "timeout": 10}, studio_locked=True)
                    marker_ms = trigger_result.get("started_ms")
                    if not trigger_result.get("ok"):
                        warnings.append("The trigger failed (see `trigger`); frames may not show it.")
                    if not marker_ms:
                        marker_ms = time.time() * 1000
                        warnings.append("The trigger never started; the marker is the local clock.")
                else:
                    marker_ms = time.time() * 1000
                remaining = marker_ms / 1000 + after + 0.3 - time.time()
                if remaining > 0:
                    time.sleep(remaining)
            finally:
                try:
                    stopped = self.wb.rpc("tools/call", {"name": "video_capture", "arguments": {
                        "studio_id": studio, "datamodel_type": "Client", "is_start": False}})
                except Exception as error:
                    # Do not hide the original failure behind the stop failure.
                    stopped = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
        if stopped.get("isError"):
            raise ValueError("Recording failed: " + json.dumps(stopped.get("content")))
        try:
            capture = json.loads(stopped["content"][0]["text"])
            artifacts = capture["artifacts"]
            manifest = json.loads(Path(artifacts["manifest"]).read_text(encoding="utf-8"))
            numerator, denominator = (int(x) for x in manifest["timing"]["time_base"].split("/"))
            times = [entry["pts"] * numerator / denominator
                     for entry in json.loads(Path(artifacts["frame_times"]).read_text(encoding="utf-8"))]
            created_ms = manifest["creation_timestamp_ms"]
            duration = manifest["video"]["duration_seconds"]
        except (KeyError, IndexError, ValueError, ZeroDivisionError, OSError) as error:
            raise ValueError(f"Unexpected recording format from Studio ({error!r}); "
                             f"reply: {json.dumps(stopped.get('content'))[:800]}")
        if not times:
            raise ValueError("The recording has no frames")
        offset = (marker_ms - created_ms) / 1000
        span = before + after
        picked = []
        for i in range(count):
            target = offset - before + span * i / (count - 1)
            index = bisect.bisect_left(times, target)
            if index > 0 and (index == len(times) or target - times[index - 1] <= times[index] - target):
                index -= 1
            if not picked or picked[-1] != index:
                picked.append(index)
        rows = math.ceil(len(picked) / columns)
        out_dir = self.data_dir / "captures" / capture["recording_id"]
        out_dir.mkdir(parents=True, exist_ok=True)
        sheet = out_dir / "sheet.png"
        select = "+".join(f"eq(n,{index})" for index in picked)
        # Stamp each cell with its time from the trigger. FFmpeg builds without
        # drawtext (no libfreetype) fall back to an unlabeled sheet.
        # FFmpeg's t counts from the first frame; pts.json may not start at 0.
        label_offset = offset - times[0]
        font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf"
        font_option = ("fontfile='" + str(font).replace("\\", "/").replace(":", "\\:") + "':") if font.is_file() else ""
        label_filter = (f"drawtext={font_option}text='%{{eif\\:(t-({label_offset:.4f}))*1000\\:d}} ms':"
                        "fontcolor=white:fontsize=h/14:box=1:boxcolor=black@0.6:boxborderw=6:x=8:y=8,")
        tile = f"scale={width}:-2,tile={min(columns, len(picked))}x{rows}"
        labeled, label_error = True, ""
        for vf in (f"select='{select}',{label_filter}{tile}", f"select='{select}',{tile}"):
            run = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", artifacts["video"], "-vf", vf,
                                  "-fps_mode", "passthrough", "-frames:v", "1", str(sheet)],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 timeout=60)
            if run.returncode == 0 and sheet.is_file():
                break
            labeled = False
            label_error = ((run.stderr or "").strip().splitlines() or [""])[-1]
        if run.returncode != 0 or not sheet.is_file():
            raise ValueError("FFmpeg could not build the sheet: " + (run.stderr or "")[-1500:])
        if not labeled:
            warnings.append(f"Cells are not stamped with times (FFmpeg drawtext failed: {label_error[:200]}).")
        frames = [{"cell": cell + 1, "frame_index": index,
                   "seconds_from_trigger": round(times[index] - offset, 3)}
                  for cell, index in enumerate(picked)]
        health = manifest.get("capture_health", {})
        if len(picked) < count:
            warnings.append(f"The recording ran at a low frame rate: {len(picked)} distinct frames, "
                            f"not {count}.")
        return {
            "sheet": str(sheet), "video": artifacts["video"], "frames": frames,
            "layout": f"{min(columns, len(picked))} columns, read left to right then down",
            "marker": "trigger start" if trigger else "time the recording reached `before`",
            "fps": round(len(times) / max(duration, 0.001), 1),
            "dropped_frames": health.get("observed_capture_drops"),
            "warnings": warnings + capture.get("warnings", []) + health.get("warnings", []),
            "trigger": trigger_result,
            "result": {"content": [{"type": "image", "mimeType": "image/png",
                                    "data": base64.b64encode(sheet.read_bytes()).decode("ascii")}]},
        }

    # ----- place_index -----

    def index_file(self, key):
        return self.data_dir / "place_index" / (re.sub(r"[^A-Za-z0-9_-]", "_", key)[:120] + ".json")

    def load_index(self, file):
        """Parsed index plus normalized columns, reused until the file changes."""
        mtime = file.stat().st_mtime_ns
        cached = self.cache.get(str(file))
        if cached and cached[0] == mtime:
            return cached[1], cached[2]
        index = json.loads(file.read_text(encoding="utf-8"))
        rows = index["rows"]
        names = [normalize(row[1]) for row in rows]
        paths = [""] * len(rows)
        for i, row in enumerate(rows):
            # Joined with "/" so a substring match never spans two names.
            paths[i] = (paths[row[0] - 1] + "/" if row[0] else "") + names[i]
        prepared = {"names": names, "paths": paths,
                    "classes": [normalize(row[2]) for row in rows],
                    "extras": [normalize(row[3]) for row in rows]}
        self.cache = {str(file): (mtime, index, prepared)}
        return index, prepared

    def build_index(self, studio, max_instances):
        token = uuid.uuid4().hex[:12]
        build = {"mode": "build", "token": token, "max_instances": max_instances}
        model = "Edit"
        try:
            meta = json.loads(self.execute(studio, model, build, "place_index.luau", readonly=True, timeout=120))
        except ValueError as error:
            # During Play, Studio only exposes the Server/Client DataModels.
            if "not available in Play mode" not in str(error):
                raise
            model = "Server"
            meta = json.loads(self.execute(studio, model, build, "place_index.luau", readonly=True, timeout=120))
        rows = []
        first = 1
        while first <= meta["count"]:
            chunk = json.loads(self.execute(studio, model, {"mode": "chunk", "token": token, "first": first,
                                                            "budget": 80_000},
                                            "place_index.luau", readonly=True, timeout=60))
            if chunk["next"] <= first:
                raise ValueError("Index transfer made no progress; build again")
            rows += chunk["rows"]
            first = chunk["next"]
        if len(rows) != meta["count"]:
            raise ValueError("Incomplete index transfer; build again")
        # A Play build includes runtime instances: keep it apart from the Edit index.
        key = self.place_key(studio) + ("-play" if model == "Server" else "")
        index = {"key": key, "place_id": meta["place_id"], "name": meta["name"], "built_at": time.time(),
                 "studio_id": studio, "datamodel": model, "truncated": meta["truncated"],
                 "services": meta.get("services", []), "collapsed": meta.get("collapsed", 0),
                 "count": len(rows), "rows": rows}
        file = self.index_file(key)
        file.parent.mkdir(parents=True, exist_ok=True)
        temp = file.with_name(f"{file.stem}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            temp.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(temp, file)
        finally:
            if temp.exists():
                temp.unlink()
        return file

    def summary(self, index):
        age = (time.time() - index.get("built_at", 0)) / 3600
        stale = {"warning": f"This index is {age:.0f} h old. Rebuild (refresh: true) if the place changed."
                 } if age > 24 else {}
        return {**stale, "key": index["key"], "place_id": index["place_id"], "name": index["name"],
                "instances": index["count"], "truncated": index["truncated"],
                "services": index.get("services", []),
                "collapsed_siblings": index.get("collapsed", 0),
                "read_from": index.get("datamodel", "Edit") + (" (Play was running: includes runtime instances)"
                                                                 if index.get("datamodel") == "Server" else ""),
                "built": time.strftime("%Y-%m-%d %H:%M", time.localtime(index.get("built_at", 0))),
                "age_hours": round(age, 1)}

    def place_key(self, studio):
        listing = self.wb.read_rpc("tools/call", {"name": "list_roblox_studios", "arguments": {}})
        text = listing["content"][0]["text"]
        for entry in json.loads(text).get("studios", []):
            if entry.get("id") == studio:
                if entry.get("placeId"):
                    return str(entry["placeId"])
                return "local-" + re.sub(r"\s*\(placeId:.*\)$", "", entry.get("name") or "")
        raise ValueError("Unknown studio_id; call list_roblox_studios")

    def place_index(self, args):
        action = args["action"]
        folder = self.data_dir / "place_index"
        if action == "list":
            indexes = []
            for file in sorted(folder.glob("*.json")) if folder.is_dir() else []:
                try:
                    indexes.append(self.summary(json.loads(file.read_text(encoding="utf-8"))))
                except (ValueError, KeyError):
                    continue
            return {"indexes": indexes}
        limit = integer(args.get("limit", 40), 1, 200, "limit")
        max_instances = integer(args.get("max_instances", 200000), 1000, 400000, "max_instances")
        studio = args.get("studio_id")
        if action == "build":
            if not studio:
                raise ValueError("build needs the studio_id of an open place")
            return self.summary(self.load_index(self.build_index(studio, max_instances))[0])
        if action != "search":
            raise ValueError("Unknown place_index action")
        query = args.get("query")
        class_name = args.get("class_name")
        if not (isinstance(query, str) and normalize(query)) and not class_name:
            raise ValueError("search needs a query, a class_name, or both")
        if studio:
            key = self.place_key(studio)
        elif args.get("place_id"):
            key = str(args["place_id"])
        else:
            raise ValueError("search needs studio_id (open place) or place_id (saved index)")
        # Prefer the Edit index; fall back to one built during Play.
        file = next((f for f in (self.index_file(key), self.index_file(key + "-play")) if f.is_file()), None)
        if studio and (args.get("refresh") or file is None):
            file = self.build_index(studio, max_instances)
        if file is None:
            raise ValueError("No saved index for that place. Open it in Studio and run build.")
        index, prepared = self.load_index(file)
        return {**self.summary(index), **self.search(index, prepared, query, class_name, limit)}

    def search(self, index, prepared, query, class_name, limit):
        rows = index["rows"]
        names, paths, classes, extras = (prepared[key] for key in ("names", "paths", "classes", "extras"))
        q = normalize(query) if isinstance(query, str) else ""
        tokens = [normalize(word) for word in (query or "").split() if normalize(word)]
        wanted = normalize(class_name) if class_name else None

        def path(i):
            chain = []
            while i >= 0:
                chain.append(rows[i][1])
                i = rows[i][0] - 1
            return chain[::-1]

        hits = []
        fuzzy = {}
        for i in range(len(rows)):
            if wanted and wanted not in classes[i]:
                continue
            if not q:
                exact = classes[i] == wanted
                hits.append((60 if exact else 40, "class" if exact else "class contains", i))
                continue
            found = score(q, tokens, names[i], paths[i], extras[i], classes[i], fuzzy)
            if found:
                hits.append((found[0], found[1], i))
        hits.sort(key=lambda hit: (-hit[0], paths[hit[2]].count("/")))
        results = []
        for value, reason, i in hits[:limit]:
            item = {"path": path(i), "class": rows[i][2], "score": value, "match": reason}
            if rows[i][3]:
                item["details"] = rows[i][3][:240]
            results.append(item)
        return {"query": query, "class_name": class_name, "total_matches": len(hits), "results": results,
                "note": "class_name matches the class name text (exact names rank first), not inheritance. "
                        "Paths are exact child names."}
