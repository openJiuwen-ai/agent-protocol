"""Persistent owner tool call deduplication."""

from contextlib import closing
import sqlite3


class ToolCallJournal:
    def __init__(self, path, *, encrypt, decrypt):
        self.path = path
        self.encrypt = encrypt
        self.decrypt = decrypt

    def begin_tool_call(self, key, fingerprint):
        """Reserve a call before executing it, or return its previous outcome."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS tool_calls (
                principal TEXT NOT NULL, session TEXT NOT NULL, call_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, outcome TEXT,
                PRIMARY KEY (principal, session, call_id)
            )""")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT fingerprint, outcome FROM tool_calls WHERE principal=? AND session=? AND call_id=?",
                key,
            ).fetchone()
            if row:
                if row[0] != fingerprint:
                    return False, {"ok": False, "error": {"error": "call_conflict",
                                                          "message": "Call ID already used with different arguments"}}
                return False, self.decrypt(row[1]) if row[1] else {
                    "ok": False, "error": {"error": "outcome_unknown", "message": "Call already accepted"},
                }
            db.execute("INSERT INTO tool_calls (principal, session, call_id, fingerprint) VALUES (?, ?, ?, ?)",
                       (*key, fingerprint))
            return True, None

    def finish_tool_call(self, key, outcome):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tool_calls SET outcome=? WHERE principal=? AND session=? AND call_id=?",
                       (self.encrypt(outcome), *key))
