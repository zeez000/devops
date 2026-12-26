import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS deaths (key TEXT PRIMARY KEY, identity TEXT, at REAL);
CREATE INDEX IF NOT EXISTS deaths_identity ON deaths(identity, at);
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT, identity TEXT, container_id TEXT, name TEXT, project TEXT,
  image TEXT, code TEXT, title TEXT, severity TEXT, confidence TEXT, status TEXT, loop INTEGER DEFAULT 0,
  count INTEGER DEFAULT 1, first_at REAL, last_at REAL, closed_at REAL, evidence TEXT);
CREATE INDEX IF NOT EXISTS cases_open ON cases(status, identity);
CREATE TABLE IF NOT EXISTS setups (
  id INTEGER PRIMARY KEY AUTOINCREMENT, identity TEXT, at REAL, config TEXT);
CREATE INDEX IF NOT EXISTS setups_identity ON setups(identity, id);
"""
LIST_COLUMNS = ("id, identity, container_id, name, project, image, code, title, severity, confidence, "
                "status, loop, count, first_at, last_at, closed_at")


class Store:
    def __init__(self, path: Path) -> None:
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def _all(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def _run(self, sql: str, args=()) -> sqlite3.Cursor:
        with self.lock, self.db:
            return self.db.execute(sql, args)

    # --- deaths: each one is handled exactly once, whoever notices it first
    def claim_death(self, key: str, identity: str, at: float) -> bool:
        return self._run("INSERT OR IGNORE INTO deaths VALUES (?,?,?)", (key, identity, at)).rowcount == 1

    def death_known(self, key: str) -> bool:
        return bool(self._all("SELECT 1 FROM deaths WHERE key=?", (key,)))

    def deaths_since(self, identity: str, since: float) -> int:
        return self._all("SELECT COUNT(*) n FROM deaths WHERE identity=? AND at>=?", (identity, since))[0]["n"]

    # --- cases
    def report(self, *, identity: str, container_id: str, name: str, project: str, image: str,
               verdict: dict, evidence: dict, at: float, loop: bool = False) -> tuple[dict, str]:
        """Open a case, or add to the open one about the same problem.

        Returns the case and what is new about it: "opened", "looping" or "".
        """
        with self.lock:
            same = self._all("SELECT * FROM cases WHERE identity=? AND code=? AND status IN ('open','noted')",
                             (identity, verdict["code"]))
            if same:
                case = same[0]
                self._run("UPDATE cases SET count=count+1, last_at=MAX(last_at,?), loop=MAX(loop,?), "
                          "container_id=? WHERE id=?", (at, int(loop), container_id, case["id"]))
                return self.case(case["id"]), "looping" if loop and not case["loop"] else ""
            cursor = self._run(
                "INSERT INTO cases (identity, container_id, name, project, image, code, title, severity, confidence,"
                " status, loop, first_at, last_at, evidence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (identity, container_id, name, project, image, verdict["code"], verdict["title"],
                 verdict["severity"], verdict["confidence"],
                 "noted" if verdict["severity"] == "low" else "open", int(loop), at, at, json.dumps(evidence)))
            return self.case(cursor.lastrowid), "opened"

    def case(self, case_id: int) -> dict | None:
        rows = self._all("SELECT * FROM cases WHERE id=?", (case_id,))
        if not rows:
            return None
        rows[0]["evidence"] = json.loads(rows[0]["evidence"])
        return rows[0]

    def cases(self, limit: int = 200) -> list[dict]:
        return self._all(f"SELECT {LIST_COLUMNS} FROM cases ORDER BY status='open' DESC, last_at DESC LIMIT ?", (limit,))

    def open_cases(self) -> list[dict]:
        return self._all(f"SELECT {LIST_COLUMNS} FROM cases WHERE status='open'")

    def finish(self, case_id: int, status: str) -> bool:
        return self._run("UPDATE cases SET status=?, closed_at=? WHERE id=? AND status IN ('open','noted')",
                         (status, time.time(), case_id)).rowcount == 1

    def related(self, project: str, identity: str, at: float) -> list[dict]:
        """Problems in the same compose project shortly before this one."""
        if not project:
            return []
        return self._all("SELECT id, name, title, last_at FROM cases WHERE project=? AND identity!=? "
                         "AND last_at BETWEEN ? AND ? ORDER BY last_at DESC LIMIT 5", (project, identity, at - 120, at))

    # --- setups: how a container was configured, to notice what changed
    def save_setup(self, identity: str, config: dict, at: float) -> None:
        with self.lock:
            last = self._all("SELECT config FROM setups WHERE identity=? ORDER BY id DESC LIMIT 1", (identity,))
            if not last or json.loads(last[0]["config"]) != config:
                self._run("INSERT INTO setups (identity, at, config) VALUES (?,?,?)",
                          (identity, at, json.dumps(config, sort_keys=True)))

    def last_two_setups(self, identity: str) -> list[dict]:
        rows = self._all("SELECT at, config FROM setups WHERE identity=? ORDER BY id DESC LIMIT 2", (identity,))
        return [{"at": row["at"], "config": json.loads(row["config"])} for row in rows]

    def prune(self, days: int) -> None:
        cutoff = time.time() - days * 86400
        self._run("DELETE FROM cases WHERE status!='open' AND last_at<?", (cutoff,))
        self._run("DELETE FROM deaths WHERE at<?", (cutoff - 2 * 86400,))
        self._run("DELETE FROM setups WHERE at<? AND id NOT IN (SELECT MAX(id) FROM setups GROUP BY identity)", (cutoff,))
