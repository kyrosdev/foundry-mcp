"""Team Test servers in Roblox's cloud (Game Server API): test server logic without Studio's Play."""
from itertools import count
import json
from pathlib import Path
import re
import time

from cloud_tools import numeric
from game_tools import read_snippet, snippet_payload
from team import integer

ROOT = Path(__file__).resolve().parent
SCOPE = "universe.place.luau-execution-session:"
READY_SECONDS = 90
SCHEMA = """
CREATE TABLE IF NOT EXISTS test_servers(id TEXT PRIMARY KEY, universe TEXT, place TEXT, version TEXT, owner TEXT, created REAL);
"""
OUTPUT = """
local wanted = {all = 0, warning = 2, error = 3}
local found = {}
for _, entry in game:GetService("LogService"):GetLogHistory() do
	if entry.messageType.Value >= wanted[payload.level] then
		local message, cut = entry.message, math.min(1000, #entry.message)
		-- Never end inside a UTF-8 character.
		while cut < #message and bit32.band(string.byte(message, cut + 1), 0xC0) == 0x80 do cut -= 1 end
		table.insert(found, {level = string.sub(entry.messageType.Name, 8), time = entry.timestamp,
			message = string.sub(message, 1, cut)})
	end
end
-- Newest first until the reply is full, then back in order.
local HttpService, size, messages = game:GetService("HttpService"), 0, {}
for index = #found, 1, -1 do
	-- Three times: in this list, then as text in the task result, then in Studio's reply (see LIMIT).
	size += #HttpService:JSONEncode(HttpService:JSONEncode(HttpService:JSONEncode(found[index])))
	if size > 45000 then break end
	table.insert(messages, 1, found[index])
end
return {total = #found, messages = messages}
"""
# Studio cuts Open Cloud replies at 50,000 characters (measured 2026-12-24). The value travels as JSON text
# inside that JSON reply, so its size there is the twice-encoded one.
LIMIT = 48_000
RETURN = """
end)()
local HttpService = game:GetService("HttpService")
if type(text) ~= "string" then text = HttpService:JSONEncode(text) end
if #HttpService:JSONEncode(HttpService:JSONEncode(text)) > LIMIT then
	text = HttpService:JSONEncode({ ok = false, stage = "encode",
		error = "The results and prints are too large for a test server reply (about 40 KB). Return or print less." })
end
return text
""".replace("LIMIT", str(LIMIT))


def schema(tool):
    string = {"type": "string"}
    return [
        tool("test_server",
             "Test server logic on a Team Test server in Roblox's cloud, without Studio's Play: several agents can test at "
             "once. start launches one from the last SAVED version (unsaved Studio edits are not in it). run executes Luau "
             "inside the game like game_luau: require() returns the game's live modules; returns values, prints and errors. "
             "output reads the server's own log. There are no players, client or viewport. It uses the experience's real "
             "DataStores, like any Team Test. A server closes after 3 minutes without a run; call stop when done.",
             {"studio_id": {**string, "description": "Any open window of the experience: supplies the permissions and the default place."},
              "action": {"enum": ["start", "run", "output", "list", "stop"]},
              "place_id": string, "version": {**string, "description": "start: a specific saved place version."},
              "server_id": {**string, "description": "Defaults to this session's newest server for the place."},
              "code": string,
              "timeout": {"type": "integer", "minimum": 1, "maximum": 60, "default": 15},
              "level": {"enum": ["warning", "error", "all"], "default": "warning"}},
             ("studio_id", "action")),
    ]


def base_path(universe, place):
    return f"/game-runtime/v1/universes/{universe}/places/{place}"


def closed(error):
    return re.search(r" -> (404|410)\b", str(error)) is not None


class TestServers:
    def __init__(self, wb):
        self.wb = wb

    def call(self, args):
        # No Studio lease or task check: nothing here touches the open window or the place.
        studio, action = args["studio_id"], args["action"]
        universe, place = self.target(studio, args.get("place_id"))
        if action == "start":
            return self.start(studio, universe, place, base_path(universe, place), args.get("version"))
        if action == "list":
            return self.list(studio, base_path(universe, place))
        server, place = self.owned(universe, place, args.get("server_id"))
        base = base_path(universe, place)
        if action == "stop":
            try:
                self.request(studio, "DELETE", f"{base}/game-servers/{server}")
            except ValueError as error:
                if not closed(error):
                    raise
            self.forget(server)
            return {"server_id": server, "stopped": True}
        if action == "run":
            return self.run(studio, base, server, args)
        if action == "output":
            level = args.get("level", "warning")
            if level not in ("warning", "error", "all"):
                raise ValueError("level must be warning, error or all")
            return {"server_id": server, **json.loads(self.task(studio, base, server, {"level": level}, OUTPUT, 15))}
        raise ValueError("Unknown test server action")

    def target(self, studio, place):
        reply = self.wb.read_rpc("tools/call", {"name": "list_roblox_studios", "arguments": {}})
        if reply.get("isError"):
            raise ValueError("Could not list Studio windows")
        row = next((row for row in json.loads(reply["content"][0]["text"])["studios"] if row["id"] == studio), None)
        if row is None:
            raise ValueError("This studio_id is not open. Call list_roblox_studios for the current ids.")
        if not row.get("persistedToCloud") or not row.get("universeId"):
            raise ValueError("Select an open window of an experience saved to Roblox")
        return numeric(str(row["universeId"])), numeric(place or str(row["placeId"]))

    def owned(self, universe, place, server):
        """Only servers this session started: the list also shows teammates' Team Tests, which are not ours to touch."""
        column, wanted = ("place", place) if server is None else ("id", server)
        with self.wb.store.connect() as db:
            row = db.execute(f"SELECT id,place FROM test_servers WHERE universe=? AND owner=? AND {column}=? "
                             "ORDER BY created DESC", (universe, self.wb.owner, wanted)).fetchone()
        if not row:
            raise ValueError("This session has no such test server for this place. Use action start.")
        return row["id"], row["place"]

    def forget(self, server):
        with self.wb.store.connect() as db:
            db.execute("DELETE FROM test_servers WHERE id=?", (server,))

    def request(self, studio, method, endpoint, body=None, deadline=0):
        """One Open Cloud call. Rate limits are retried three times, and until the deadline when there is one."""
        reading = method == "GET"
        for attempt in count():
            try:
                return self.wb.workflows.cloud(studio, method, endpoint, SCOPE + ("read" if reading else "write"),
                                               body, readonly=reading)
            except ValueError as error:
                # 429 means the request was refused, so even a write is safe to send again.
                if not re.search(r" -> 429\b", str(error)) or attempt >= 3 and time.monotonic() > deadline:
                    raise
                time.sleep(min(2 * 2 ** attempt, 10))

    def start(self, studio, universe, place, base, version):
        pinned = "/versions/" + numeric(version) if version else ""
        created = self.request(studio, "POST", base + pinned + "/game-servers", {"serverType": "TEAM_TEST"})
        match = re.fullmatch(rf"universes/{universe}/places/{place}/versions/(\d+)/game-servers/([\w-]+)",
                             created.get("path", ""))
        if not match:
            raise ValueError("Roblox returned an unexpected test server: " + json.dumps(created)[:500])
        version, server = match.groups()
        with self.wb.store.connect() as db:
            db.execute("DELETE FROM test_servers WHERE created<?", (time.time() - 86400,))
            db.execute("INSERT INTO test_servers VALUES(?,?,?,?,?,?)",
                       (server, universe, place, version, self.wb.owner, time.time()))
        deadline = time.monotonic() + READY_SECONDS
        status = created.get("status")
        while status == "PENDING" and time.monotonic() < deadline:
            time.sleep(2)
            status = self.request(studio, "GET", f"{base}/game-servers/{server}").get("status")
        return {"server_id": server, "place_id": place, "version": int(version), "status": status,
                "ready": status == "READY", "blocked": status != "READY"}

    def list(self, studio, base):
        reply = self.request(studio, "GET", base + "/game-servers")
        with self.wb.store.connect() as db:
            mine = {row["id"] for row in db.execute("SELECT id FROM test_servers WHERE owner=?", (self.wb.owner,))}
        servers = [{"server_id": row["path"].rsplit("/", 1)[-1], "version": row.get("placeVersion"),
                    "status": row.get("status"), "created": row.get("createTime")}
                   for row in reply.get("gameServers", []) if row.get("serverType") == "TEAM_TEST"]
        return {"servers": [{**row, "yours": row["server_id"] in mine} for row in servers]}

    def run(self, studio, base, server, args):
        code = args.get("code")
        payload = snippet_payload(code, integer(args.get("timeout", 15), 1, 60, "timeout"))
        # The API runs its scripts sandboxed: they cannot require() the game's modules. The temporary Script
        # that game_luau.luau creates runs as part of the game, so it can.
        text = self.task(studio, base, server, payload, (ROOT / "game_luau.luau").read_text(encoding="utf-8"),
                         payload["timeout"] + 10)
        return {"server_id": server, **read_snippet(text, code)}

    def task(self, studio, base, server, payload, code, timeout):
        """Send one script to the server, wait for it and return its value as text (JSON unless it is a string)."""
        raw = json.dumps(payload, ensure_ascii=True, allow_nan=False)
        script = 'local payload=game:GetService("HttpService"):JSONDecode(' + json.dumps(raw) + ')\n'
        script += "local text = (function()\n" + code + RETURN
        tasks = f"{base}/game-servers/{server}/tasks"
        try:
            task = self.request(studio, "POST", tasks, {"script": script, "timeoutSeconds": timeout})
        except ValueError as error:
            if closed(error):
                self.forget(server)
                raise ValueError("The test server is closed (it stops after 3 minutes without a run). Use action start.") from None
            raise
        identifier = task.get("path", "").rsplit("/", 1)[-1]
        if not re.fullmatch(r"[\w-]+", identifier):
            raise ValueError("Roblox returned an unexpected task")
        deadline, wait = time.monotonic() + timeout + 15, 0.4
        while task.get("state") in ("QUEUED", "PROCESSING"):
            if time.monotonic() > deadline:
                raise ValueError(f"The test server did not answer in {timeout + 15} s; the code may still be running")
            time.sleep(wait)
            wait = min(wait * 2, 3)  # all requests together are limited to 45 per minute
            # The code already ran: losing its result to a rate limit would make the agent run it again.
            task = self.request(studio, "GET", f"{tasks}/{identifier}", deadline=deadline + 60)
        results = task.get("output", {}).get("results")
        if task.get("state") != "COMPLETE" or not results:
            raise ValueError("The test server rejected the script: " + json.dumps(task.get("error") or task)[:1500])
        return json.loads(results[0])
