"""Single-host shared, append-only SQLite fixture bus."""
from __future__ import annotations

from pathlib import Path
import sqlite3

ACTORS = ("alice","bob","casey")
ROOMS = ("general","lab")
EVENT_CAP = 512
DB_MAGIC = 0x544C5753
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS actor(name TEXT PRIMARY KEY, active INTEGER NOT NULL, rev INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS members(actor TEXT NOT NULL, room TEXT NOT NULL, PRIMARY KEY(actor,room))",
    """CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL,
         room TEXT NOT NULL,msg_id TEXT NOT NULL,kind TEXT NOT NULL,body BLOB NOT NULL,UNIQUE(actor,msg_id))""",
)


class Refused(Exception):
    """Fixed reason that can safely cross the fixture boundary."""


class Bus:
    def __init__(self,path):
        path = Path(path)
        if path.is_symlink():
            raise Refused("invalid_bus_path")
        self.db = sqlite3.connect(path,timeout=1.0,isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("BEGIN IMMEDIATE")
            stamp = self.db.execute("PRAGMA application_id").fetchone()[0]
            tables = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if stamp != DB_MAGIC and (stamp != 0 or tables):
                raise Refused("unrelated_database")
            for schema in SCHEMA:
                self.db.execute(schema)
            self.db.execute(f"PRAGMA application_id={DB_MAGIC}")
            self.db.executemany("INSERT OR IGNORE INTO actor VALUES(?,1,0)",[(a,) for a in ACTORS])
            self.db.commit()
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def authority(self,actor):
        row = self.db.execute("SELECT active,rev FROM actor WHERE name=?",(actor,)).fetchone()
        return (bool(row["active"]),row["rev"]) if row else (False,-1)

    def member(self,actor,room):
        return self.db.execute("SELECT 1 FROM members WHERE actor=? AND room=?",(actor,room)).fetchone() is not None

    def rooms(self,actor):
        return [r["room"] for r in self.db.execute("SELECT room FROM members WHERE actor=? ORDER BY room",(actor,))]

    def highwater(self):
        return self.db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]

    def events_after(self,after):
        return [dict(row) for row in self.db.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT 32",(after,))]

    def disable(self,actor):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("UPDATE actor SET active=0,rev=rev+1 WHERE name=? AND active=1",(actor,))
            self.db.execute("DELETE FROM members WHERE actor=?",(actor,))
        return self.authority(actor)

    def mutate(self,actor,revision,room,op,frame):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.authority(actor) != (True,revision):
                return {"result":"authority_changed"}
            if op != "join" and not self.member(actor,room):
                return {"result":"membership_changed"}
            if op == "join":
                self.db.execute("INSERT OR IGNORE INTO members VALUES(?,?)",(actor,room))
                return {"result":"committed","watermark":self.highwater()}
            if op == "leave":
                self.db.execute("DELETE FROM members WHERE actor=? AND room=?",(actor,room))
                return {"result":"committed"}
            old = self.db.execute("SELECT room,kind,body,seq FROM events WHERE actor=? AND msg_id=?",
                                  (actor,frame.msg_id)).fetchone()
            if old:
                if (old["room"],old["kind"],old["body"]) == (room,frame.kind,frame.body):
                    return {"result":"duplicate","seq":old["seq"]}
                return {"result":"message_id_conflict"}
            if self.highwater() >= EVENT_CAP:
                return {"result":"fixture_bus_full"}
            cur = self.db.execute("INSERT INTO events(actor,room,msg_id,kind,body) VALUES(?,?,?,?,?)",
                                  (actor,room,frame.msg_id,frame.kind,frame.body))
            return {"result":"committed","seq":cur.lastrowid}
