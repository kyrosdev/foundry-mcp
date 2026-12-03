"""Take turns on a shared Studio Play session: a queue per Studio window, the first entry holds Play."""
import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS play_queue(studio TEXT, owner TEXT, note TEXT, joined REAL, expires REAL,
    PRIMARY KEY(studio, owner));
"""


def schema(tool):
    return [
        tool("play_queue",
             "Take turns on Play in a shared Studio window. join puts you in the queue (or renews your place); the first "
             "entry holds Play, and while anyone holds it, Play can only be started or stopped through Foundry by the holder. "
             "leave when done (force: also remove the holder, for a stuck session). status shows the queue. "
             "Entries expire after ttl and when their session disconnects. An empty queue blocks nobody.",
             {"studio_id": {"type": "string"}, "action": {"enum": ["join", "leave", "status"]},
              "ttl": {"type": "integer", "minimum": 60, "maximum": 3600, "default": 900},
              "note": {"type": "string", "maxLength": 120, "description": "What you are testing, shown to the others."},
              "force": {"type": "boolean", "default": False}},
             ("studio_id", "action"), destructive=False),
    ]


class PlayQueue:
    def __init__(self, workbench):
        self.wb = workbench

    def entries(self, db, studio):
        db.execute("DELETE FROM play_queue WHERE expires < ?", (time.time(),))
        rows = db.execute("""SELECT q.owner, q.note, q.joined, q.expires, s.label FROM play_queue q
                             LEFT JOIN sessions s ON s.id = q.owner WHERE q.studio=? ORDER BY q.joined, q.owner""",
                          (studio,)).fetchall()
        now = time.time()
        return [{"position": index + 1, "session": row["owner"], "label": row["label"] or "another session",
                 "note": row["note"] or "", "seconds_left": max(0, round(row["expires"] - now))}
                for index, row in enumerate(rows)]

    def report(self, db, studio):
        queue = self.entries(db, studio)
        mine = next((entry["position"] for entry in queue if entry["session"] == self.wb.owner), None)
        return {"studio_id": studio, "your_position": mine, "holder": queue[0] if queue else None, "queue": queue}

    def call(self, args):
        studio, action = args["studio_id"], args["action"]
        if not isinstance(studio, str) or not studio:
            raise ValueError("Supply studio_id")
        owner = self.wb.owner
        with self.wb.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if action == "join":
                ttl = args.get("ttl", 900)
                if type(ttl) is not int or not 60 <= ttl <= 3600:
                    raise ValueError("ttl must be 60..3600 seconds")
                note = args.get("note", "")
                if not isinstance(note, str) or len(note) > 120:
                    raise ValueError("note must be up to 120 characters")
                self.entries(db, studio)
                now = time.time()
                updated = db.execute("UPDATE play_queue SET expires=?, note=? WHERE studio=? AND owner=?",
                                     (now + ttl, note, studio, owner)).rowcount
                if not updated:
                    db.execute("INSERT INTO play_queue VALUES(?,?,?,?,?)", (studio, owner, note, now, now + ttl))
                result = self.report(db, studio)
                result["next_step"] = ("You hold Play here. Start and stop it as needed, then leave the queue."
                                       if result["your_position"] == 1 else
                                       "Wait for your turn: call status, then start Play once your_position is 1.")
                return result
            if action == "leave":
                removed = db.execute("DELETE FROM play_queue WHERE studio=? AND owner=?", (studio, owner)).rowcount
                if args.get("force"):
                    queue = self.entries(db, studio)
                    if queue:
                        removed += db.execute("DELETE FROM play_queue WHERE studio=? AND owner=?",
                                              (studio, queue[0]["session"])).rowcount
                return {"left": bool(removed), **self.report(db, studio)}
            if action == "status":
                return self.report(db, studio)
        raise ValueError("Use join, leave or status")

    def check(self, studio):
        """Raise when someone else holds Play in this Studio window."""
        with self.wb.store.connect() as db:
            queue = self.entries(db, studio)
        if not queue or queue[0]["session"] == self.wb.owner:
            return
        holder = queue[0]
        note = f' ({holder["note"]})' if holder["note"] else ""
        join = json.dumps({"studio_id": studio, "action": "join"})
        force = json.dumps({"studio_id": studio, "action": "leave", "force": True})
        raise ValueError(f'Play in this Studio is reserved by {holder["label"]} (session {holder["session"][:8]}){note} '
                         f'for {holder["seconds_left"]} more s. Join the queue with extra_play_queue {join} and wait for your turn. '
                         f'If that session is stuck, remove it with extra_play_queue {force}.')

    def close(self, owners):
        with self.wb.store.connect() as db:
            db.executemany("DELETE FROM play_queue WHERE owner=?", [(owner,) for owner in owners])
