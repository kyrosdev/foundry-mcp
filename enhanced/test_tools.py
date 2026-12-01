"""Tools for testing gameplay: per-frame traces inside the running game, reading
animations in Edit mode, and pre-test checks (Rojo sync, packages to publish).
Universal: no code is needed in the game."""
import json
import math
from pathlib import Path
import uuid

from team import integer
from game_tools import number, snippet_lines

ROOT = Path(__file__).resolve().parent

_TRACE_LOOP = '''
assert(type(__sampler) == "function", "code must return a function that returns the values to record")
-- Heartbeat runs every frame on both sides, also while Studio is in the background.
local __signal = game:GetService("RunService").Heartbeat
local __frames, __start = {{}}, os.clock()
local __marker = __start + {before}
local __finish = __marker + {after}
local __fired, __errors, __sampler_error, __trigger_error = false, 0, nil, nil
-- Running statistics over every frame, so one-frame spikes are never lost to sampling.
local __stats, __order = {{}}, {{}}
local function __note(key, value, t)
	local kind = typeof(value)
	if kind == "CFrame" then
		value, kind = value.Position, "Vector3"
	end
	local s = __stats[key]
	if not s then
		s = {{ kind = kind, first = value, changes = {{}}, change_count = 0, axes = {{}} }}
		__stats[key] = s
		table.insert(__order, key)
	elseif s.kind ~= kind then
		s.kind = "mixed"
	end
	if s.kind == "number" then
		if s.min == nil or value < s.min then s.min, s.t_min = value, t end
		if s.max == nil or value > s.max then s.max, s.t_max = value, t end
	elseif s.kind == "Vector3" then
		for _, axis in {{ "X", "Y", "Z" }} do
			local a = s.axes[axis] or {{}}
			s.axes[axis] = a
			local v = value[axis]
			if a.min == nil or v < a.min then a.min, a.t_min = v, t end
			if a.max == nil or v > a.max then a.max, a.t_max = v, t end
		end
		if s.previous then
			local step = (value - s.previous).Magnitude
			s.path = (s.path or 0) + step
			if s.jump == nil or step > s.jump then s.jump, s.t_jump = step, t end
		end
		s.previous = value
	elseif s.last ~= value or s.change_count == 0 then
		s.change_count += 1
		if #s.changes < 20 then table.insert(s.changes, {{ t = t, value = value }}) end
	end
	s.last = value
end
while true do
	local __now = os.clock()
	if not __fired and __now >= __marker then
		__fired = true
		if __trigger then
			task.spawn(function()
				local ok, problem = xpcall(__trigger, debug.traceback)
				if not ok then __trigger_error = tostring(problem) end
			end)
		end
	end
	local __t = __now - __marker
	local __ok, __value = pcall(__sampler)
	if not __ok then
		__errors += 1
		__sampler_error = __sampler_error or tostring(__value)
		__value = "error"
	end
	if type(__value) == "table" then
		for key, item in __value do __note(tostring(key), item, __t) end
	else
		__note("value", __value, __t)
	end
	table.insert(__frames, {{ t = __t, v = __value }})
	if __now >= __finish or #__frames >= 5000 then break end
	__signal:Wait()
end
local __summary = {{}}
for _, key in __order do
	local s = __stats[key]
	if s.kind == "number" then
		__summary[key] = {{ min = s.min, t_min = s.t_min, max = s.max, t_max = s.t_max, first = s.first, last = s.last }}
	elseif s.kind == "Vector3" then
		__summary[key] = {{ axes = s.axes, first = s.first, last = s.last, path_length = s.path or 0,
			displacement = (s.last - s.first).Magnitude,
			largest_frame_jump = {{ t = s.t_jump, distance = s.jump or 0 }} }}
	else
		__summary[key] = {{ changes = s.changes, change_count = s.change_count }}
	end
end
-- Evenly spaced frames for reading, always ending with the last one.
local __total, __rows = #__frames, {{}}
local __step, __i = math.max(1, __total / {rows}), 1
while __i <= __total and #__rows < {rows} do
	table.insert(__rows, __frames[math.floor(__i)])
	__i += __step
end
__rows[#__rows] = __frames[__total]
return {{ frames = __rows, total_frames = __total, summary = __summary, sampler_errors = __errors,
	sampler_error = __sampler_error, trigger_fired = __fired, trigger_error = __trigger_error }}'''

SCRIPT_SUFFIXES = (
    (".server.luau", "Script"), (".server.lua", "Script"),
    (".client.luau", "LocalScript"), (".client.lua", "LocalScript"),
    (".luau", "ModuleScript"), (".lua", "ModuleScript"),
)


def schema(tool):
    string = {"type": "string"}
    path = {"type": "array", "items": string, "minItems": 1, "maxItems": 64}
    return [
        tool("game_trace",
             "Record values every frame inside the running game (Play). `code` runs once as in game_luau and must "
             "return a function; that function is called every frame (Heartbeat) "
             "and its return value is recorded, e.g. `local root = ... return function() return {pos = "
             "root.Position} end`. An optional `trigger` runs `before` seconds in. Returns frames with time from "
             "the trigger plus, over every frame, min/max, path length, largest jump and changes per value.",
             {"studio_id": string, "datamodel_type": {"enum": ["Client", "Server"], "default": "Client"},
              "code": string, "trigger": string,
              "before": {"type": "number", "minimum": 0, "maximum": 5, "default": 0.2},
              "after": {"type": "number", "minimum": 0.1, "maximum": 10, "default": 2},
              "rows": {"type": "integer", "minimum": 10, "maximum": 200, "default": 120}},
             ("studio_id", "code")),
        tool("animation_read",
             "Read an animation in Edit mode, without Play: length, loop, priority, keyframe times and names, "
             "markers and animated joints (`joints` adds each keyframe's pose for those joints). Give `path` (a "
             "KeyframeSequence or Animation) or `asset_id`. With `rig` and `times`, poses the rig at each time, "
             "screenshots it and restores it.",
             {"studio_id": string, "path": path, "asset_id": string,
              "joints": {"type": "array", "items": string, "maxItems": 12},
              "rig": path, "times": {"type": "array", "items": {"type": "number", "minimum": 0},
                                     "minItems": 1, "maxItems": 6}},
             ("studio_id",), destructive=False),
        tool("pretest",
             "Check before testing: is Play running, do the scripts in Studio match the Rojo project on disk (a "
             "mismatch means Rojo is stopped or Play started before the sync), and which packages differ from "
             "their published version and need publishing. `project` overrides the *.project.json file.",
             {"studio_id": string, "project": string,
              "checks": {"type": "array", "items": {"enum": ["rojo", "packages"]}},
              "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}},
             ("studio_id",), readonly=True),
    ]


def fnv(data):
    """32-bit FNV-1a over UTF-8 bytes, matching pretest.luau."""
    value = 2166136261
    for byte in data.encode("utf-8") if isinstance(data, str) else data:
        value = ((value ^ byte) * 16777619) & 0xFFFFFFFF
    return value


def script_name(filename):
    for suffix, cls in SCRIPT_SUFFIXES:
        if filename.endswith(suffix):
            return filename[:-len(suffix)], cls
    return None


def rojo_scripts(project_file):
    """Map instance paths to script files the way Rojo syncs them."""
    found = {}
    visited = set()  # (folder, instance path) pairs already walked: links cannot loop
    active = []  # projects being read, outermost first: a project cannot contain itself

    def nested(directory, path, depth):
        # Rojo treats a folder with default.project.json as that project.
        file = directory / "default.project.json"
        # A project that points back at its own folder is read as a plain folder.
        if depth < 8 and file.is_file() and str(file.resolve()).casefold() not in active:
            project(file, path, depth + 1)
            return True
        return False

    def add_dir(directory, path, depth):
        real = ("dir", str(directory.resolve()).casefold(), tuple(path))
        if real in visited:
            return
        visited.add(real)
        if nested(directory, path, depth):
            return
        for entry in sorted(directory.iterdir()):
            if entry.is_dir():
                add_dir(entry, path + [entry.name], depth)
                continue
            named = script_name(entry.name)
            if named:
                stem, _ = named
                found[tuple(path if stem == "init" else path + [stem])] = entry

    def node(value, path, base, depth):
        target = value.get("$path")
        if isinstance(target, dict):
            target = target.get("optional")
        if isinstance(target, str):
            location = base / target
            if location.is_dir():
                add_dir(location, path, depth)
            elif location.is_file() and location.name.endswith(".project.json"):
                project(location, path, depth + 1)
            elif location.is_file() and script_name(location.name):
                found[tuple(path)] = location
        for key, child in value.items():
            if not key.startswith("$") and isinstance(child, dict):
                node(child, path + [key], base, depth)

    def project(file, path, depth):
        key = str(Path(file).resolve()).casefold()
        if key in active or depth > 8:
            return
        active.append(key)
        try:
            data = json.loads(Path(file).read_text(encoding="utf-8"))
            node(data["tree"], path, Path(file).parent, depth)
        finally:
            active.pop()

    project(project_file, [], 0)
    return found


class TestTools:
    def __init__(self, wb):
        self.wb = wb

    def call(self, name, args):
        if name == "game_trace":
            return self.trace(args)
        if name == "animation_read":
            return self.animation(args)
        if name == "pretest":
            return self.pretest(args)
        raise ValueError("Unknown test tool")

    def execute(self, studio, model, payload, script, readonly=True, timeout=None):
        return json.loads(self.wb.game.execute(studio, model, payload, script, readonly=readonly, timeout=timeout))

    # ----- game_trace -----

    def trace(self, args):
        code = args["code"]
        trigger = args.get("trigger")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code must return a sampling function")
        if trigger is not None and (not isinstance(trigger, str) or not trigger.strip()):
            raise ValueError("trigger must be Luau source")
        before = number(args.get("before", 0.2), 0, 5, "before")
        after = number(args.get("after", 2), 0.1, 10, "after")
        rows = integer(args.get("rows", 120), 10, 200, "rows")
        lines = ["local __sampler = (function()"]
        regions = [(2, code.count("\n") + 1, "code")]
        lines += code.split("\n") + ["end)()"]
        if trigger:
            lines.append("local __trigger = function()")
            regions.append((len(lines) + 1, trigger.count("\n") + 1, "trigger"))
            lines += trigger.split("\n") + ["end"]
        else:
            lines.append("local __trigger = nil")
        lines += _TRACE_LOOP.format(before=before, after=after, rows=rows).split("\n")
        result = self.wb.game.game_luau({
            "studio_id": args["studio_id"], "datamodel_type": args.get("datamodel_type", "Client"),
            "code": "\n".join(lines), "timeout": min(30, math.ceil(before + after + 8)),
        }, regions=regions)
        if not result.get("ok"):
            return result
        data = result["results"][0]
        frames = data.get("frames", [])
        if isinstance(frames, dict):  # encoder truncation wrapper
            frames = frames.get("first_200", [])
        report = {"ok": True, "datamodel_type": result["datamodel_type"], "total_frames": data.get("total_frames"),
                  "fps": round(data.get("total_frames", 0) / (before + after), 1),
                  "trigger_fired": data.get("trigger_fired"), "summary": data.get("summary", {}),
                  "frames": frames, "logs": result.get("logs", []),
                  "note": "t is seconds from the trigger (or from `before` without one). The summary covers every "
                          "frame; `frames` are evenly spaced picks ending with the last one. Values nested deeper "
                          "than 5 levels or tables over 200 entries are cut.", "blocked": False}
        if data.get("sampler_errors"):
            report["sampler_errors"] = data["sampler_errors"]
            report["sampler_error"] = snippet_lines(str(data.get("sampler_error")), regions)
        if data.get("trigger_error"):
            report["trigger_error"] = snippet_lines(str(data["trigger_error"]), regions)
            report["blocked"] = True
        return report

    # ----- animation_read -----

    def animation(self, args):
        studio = args["studio_id"]
        source = {}
        if args.get("path"):
            source["path"] = args["path"]
        elif args.get("asset_id"):
            source["asset_id"] = str(args["asset_id"])
        else:
            raise ValueError("Give path (KeyframeSequence or Animation) or asset_id")
        try:
            summary = self.execute(studio, "Edit", {**source, "mode": "read", "joints": args.get("joints", [])},
                                   "animation_read.luau", timeout=60)
        except ValueError as error:
            if "not available in Play mode" in str(error):
                raise ValueError("Animation reading needs Edit mode. Stop Play first.")
            raise
        if not args.get("rig"):
            return summary
        times = args.get("times") or [0]
        if not isinstance(times, list) or not 1 <= len(times) <= 6:
            raise ValueError("times takes 1..6 values")
        self.wb.team.authorize_studio_action(studio)
        moments = [number(moment, 0, 3600, "time") for moment in times]
        images, poses, warnings = [], [], []
        with self.wb.store.lease("studio:" + studio, self.wb.owner):
            for index, moment in enumerate(moments):
                token = uuid.uuid4().hex[:12]
                try:
                    pose = self.execute(studio, "Edit", {**source, "mode": "pose", "rig": args["rig"],
                                                         "time": moment, "token": token},
                                        "animation_read.luau", readonly=False, timeout=60)
                    center, look, size = pose["center"], pose["look"], pose["size"]
                    distance = size * 1.4 + 3
                    camera = [center[i] + look[i] * distance for i in range(3)]
                    camera[1] += size * 0.15
                    shot = self.wb.rpc("tools/call", {"name": "screen_capture", "arguments": {
                        "studio_id": studio, "capture_id": f"FoundryAnimation_{index + 1}",
                        "camera_position": camera, "look_at_position": center}})
                    shots = [block for block in shot.get("content", []) if block.get("type") == "image"]
                    if shot.get("isError") or not shots:
                        poses.append({"time": round(pose["time"], 3), "error": "screen_capture returned no image"})
                    else:
                        images += shots[:1]
                        poses.append({"time": round(pose["time"], 3), "image": len(images)})
                finally:
                    # Restore even when the pose call failed or timed out after Luau ran.
                    try:
                        restored = self.execute(studio, "Edit", {**source, "mode": "restore", "token": token},
                                                "animation_read.luau", readonly=False, timeout=30)
                        if not restored.get("restored"):
                            warnings.append(f"Pose {index + 1}: nothing to restore (the pose never applied).")
                    except Exception as error:
                        warnings.append(f"Pose {index + 1}: restore failed ({error}); check the rig.")
        summary["poses"] = poses
        summary["warnings"] = warnings
        summary["note"] = ("Each pose saves and restores the rig's joints. Posing adds and removes an Animation (and an "
                           "Animator if the rig had none), so Studio may mark the place as changed. Captures come out "
                           "dark if Studio is in the background.")
        summary["result"] = {"content": images}
        return summary

    # ----- pretest -----

    def candidate_projects(self, roots):
        """*.project.json files under the given (folder, depth) roots, skipping dependency folders."""
        skip = {"node_modules", "packages", "roblox_packages", "_index", "appdata", "library", "temp"}
        found, seen = [], set()
        for root, depth in roots:
            if not root.is_dir():
                continue
            pending = [(root, 0)]
            while pending and len(found) < 12:
                folder, level = pending.pop(0)
                try:
                    entries = sorted(folder.iterdir())
                except OSError:
                    continue
                for entry in entries:
                    name = entry.name.casefold()
                    if entry.is_file() and name.endswith(".project.json"):
                        key = str(entry.resolve()).casefold()
                        if key not in seen:
                            seen.add(key)
                            found.append(entry)
                    elif (entry.is_dir() and level < depth and not name.startswith(".") and name not in skip
                          and not entry.is_symlink()):
                        pending.append((entry, level + 1))
        # default.project.json first, so it wins ties over test/build variants.
        return sorted(found, key=lambda file: file.name != "default.project.json")

    def project_file(self, studio, args, model):
        """The project given, or the nearby one whose own scripts exist in this place."""
        if args.get("project"):
            file = Path(args["project"])
            return (file, "given") if file.is_file() else (None, "not found: " + str(file))
        try:
            workspace = [(Path(self.wb.workspace), 3)]
        except Exception:
            workspace = []
        home = Path.home()
        elsewhere = [(home / name, 2) for name in ("Documents", "OneDrive/Documentos", "OneDrive/Documents",
                                                   "Desktop", "Projects")]
        dependency = {"packages", "roblox_packages", "_index", ".pesde", "node_modules"}
        for roots in (workspace, elsewhere):
            best, best_share = None, 0.0
            for file in self.candidate_projects(roots):
                try:
                    paths = list(rojo_scripts(file))
                except (OSError, ValueError, KeyError, AttributeError, RecursionError):
                    continue
                # Judge a project by its own scripts, not by shared dependencies.
                own = [p for p in paths if not any(part.casefold() in dependency for part in p)] or paths
                sample = own[::max(1, len(own) // 60)][:60]
                if not sample:
                    continue
                states = self.execute(studio, model, {"mode": "scripts", "paths": [list(p) for p in sample]},
                                      "pretest.luau", timeout=60)
                share = sum(state["state"] == "ok" for state in states) / len(sample)
                if share > best_share:
                    best, best_share = file, share
            if best is not None and best_share >= 0.6:
                return best, f"auto-detected ({best_share:.0%} of its scripts exist in this place)"
        return None, "no nearby *.project.json matches this place"

    def pretest(self, args):
        studio = args["studio_id"]
        checks = args.get("checks") or ["rojo", "packages"]
        limit = integer(args.get("limit", 20), 1, 50, "limit")
        state = self.wb.read_rpc("tools/call", {"name": "get_studio_state", "arguments": {"studio_id": studio}})
        state_text = "\n".join(b.get("text", "") for b in state.get("content", []) if b.get("type") == "text")
        if state.get("isError") or "Current Studio Mode" not in state_text:
            raise ValueError("Could not read the Studio state: " + state_text[:300])
        playing = "Current Studio Mode: Edit" not in state_text
        report = {"playing": playing, "advice": []}
        if "rojo" in checks:
            report["rojo"] = self.rojo_check(studio, args, playing)
            rojo = report["rojo"]
            if rojo.get("differs_count"):
                report["advice"].append(
                    f"{rojo['differs_count']} scripts in Studio differ from disk. Check that Rojo is serving and "
                    "connected" + (", then restart Play." if playing else "."))
            if rojo.get("missing_count"):
                report["advice"].append(
                    f"{rojo['missing_count']} scripts from disk are not in Studio: new files Rojo has not synced, "
                    "or modules the game moves at runtime" + (" (common during Play)." if playing else "."))
            if rojo.get("not_script_count"):
                report["advice"].append(f"{rojo['not_script_count']} script files map to instances that are not "
                                        "scripts in Studio.")
        if "packages" in checks:
            if playing:
                report["packages"] = {"skipped": "Stop Play to compare packages (Edit mode only)."}
            else:
                result = self.execute(studio, "Edit", {"mode": "packages", "limit": limit}, "pretest.luau",
                                      timeout=60 + 10 * limit)
                report["packages"] = result["packages"]
                if result["total"] > len(result["packages"]):
                    report["packages_truncated"] = (f"Checked {len(result['packages'])} of {result['total']} "
                                                    "packages; raise limit.")
                for item in result["packages"]:
                    if item.get("differs"):
                        report["advice"].append(f"{item['path']} differs from its published version "
                                                f"({item['changed']} changed, {item['added']} added, "
                                                f"{item['removed']} removed): publish it, or update it if a "
                                                "teammate published first.")
                    elif item.get("error"):
                        report["advice"].append(f"{item['path']}: {item['error']}")
        if not report["advice"]:
            report["advice"].append("Nothing to fix.")
        return report

    def rojo_check(self, studio, args, playing):
        model = "Server" if playing else "Edit"
        file, how = self.project_file(studio, args, model)
        if file is None:
            return {"skipped": f"Rojo project: {how}. Pass `project` with the *.project.json path."}
        mapping = rojo_scripts(file)
        paths = list(mapping)
        states = []
        for first in range(0, len(paths), 300):
            batch = [list(p) for p in paths[first:first + 300]]
            states += self.execute(studio, model, {"mode": "scripts", "paths": batch}, "pretest.luau", timeout=120)
        buckets = {"differs": [], "missing": [], "not_script": [], "error": []}
        for path, state in zip(paths, states):
            entry = {"instance": ".".join(path), "file": str(mapping[path])}
            if state["state"] == "ok":
                # Bytes, not text mode: Studio keeps lone CRs and invalid UTF-8 as they are.
                data = mapping[path].read_bytes().replace(b"\r\n", b"\n")
                if fnv(data) != state["hash"]:
                    buckets["differs"].append(entry)
            else:
                buckets.setdefault(state["state"], []).append(entry)
        report = {"project": str(file), "project_source": how, "read_from": model, "scripts": len(paths),
                  "matching": len(paths) - sum(len(items) for items in buckets.values()),
                  "note": "Covers script files only (.luau/.lua), not .rbxm, .model.json or meta files."}
        for name, items in buckets.items():
            report[name + "_count"] = len(items)
            if items:
                report[name] = items[:30]
        return report
