"""Durable OPA tasks, messages, receipts and confirmation journal."""

from contextlib import closing, contextmanager
from hashlib import sha256
import hmac
import json
import sqlite3
import time



SKILL_TOOLS = {
    "owner": ["opa_find", "opa_send", "opa_task", "opa_close", "run_skill_command"],
    "secretary": ["opa_ask", "opa_notify", "opa_close", "run_skill_command"],
}


class OPAStateStore:
    def __init__(self, path, *, encrypt, decrypt, audit_key):
        self.path = path
        self.encrypt = encrypt
        self.decrypt = decrypt
        self.audit_key = audit_key
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS skill_tools (
                member TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                member TEXT, task TEXT, role TEXT, state TEXT NOT NULL, body TEXT NOT NULL,
                updated_at REAL,
                PRIMARY KEY (member, task, role))""")
            if "updated_at" not in {column[1] for column in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("ALTER TABLE tasks ADD COLUMN updated_at REAL")
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                member TEXT, direction TEXT, sender TEXT, id TEXT, task TEXT NOT NULL,
                fingerprint BLOB NOT NULL, body TEXT NOT NULL, receipt TEXT,
                PRIMARY KEY (member, direction, sender, id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS confirm_requests (
                id TEXT PRIMARY KEY, task TEXT NOT NULL, state TEXT NOT NULL,
                body TEXT NOT NULL, outcome TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS audit_log (
                sequence INTEGER PRIMARY KEY, at REAL NOT NULL, event TEXT NOT NULL,
                subject TEXT NOT NULL, previous TEXT NOT NULL, digest TEXT NOT NULL)""")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _audit(self, db, event, subject):
        previous = db.execute("SELECT sequence, digest FROM audit_log ORDER BY sequence DESC LIMIT 1").fetchone()
        sequence, parent = (previous[0] + 1, previous[1]) if previous else (1, "")
        at = time.time()
        material = json.dumps([sequence, at, event, subject, parent], separators=(",", ":")).encode()
        digest = hmac.new(self.audit_key, material, sha256).hexdigest()
        db.execute("INSERT INTO audit_log VALUES (?, ?, ?, ?, ?, ?)",
                   (sequence, at, event, subject, parent, digest))

    def verify_audit(self):
        with closing(sqlite3.connect(self.path)) as db:
            previous = ""
            for sequence, row in enumerate(db.execute("SELECT * FROM audit_log ORDER BY sequence"), 1):
                number, at, event, subject, parent, digest = row
                material = json.dumps([number, at, event, subject, parent], separators=(",", ":")).encode()
                if (sequence != number or parent != previous
                        or not hmac.compare_digest(digest, hmac.new(self.audit_key, material, sha256).hexdigest())):
                    return False
                previous = digest
        return True

    def skill_tools(self, member):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT body FROM skill_tools WHERE member=?", (member.casefold(),)).fetchone()
        saved = self.decrypt(row[0]) if row else SKILL_TOOLS
        return {role: [name for name in names if name in saved.get(role, [])]
                for role, names in SKILL_TOOLS.items()}

    def save_skill_tools(self, member, enabled):
        if not isinstance(enabled, dict) or enabled.keys() != SKILL_TOOLS.keys():
            raise ValueError("Expected both session roles")
        for role, names in enabled.items():
            if (not isinstance(names, list) or any(name not in SKILL_TOOLS[role] for name in names)
                    or len(names) != len(set(names))):
                raise ValueError("Invalid role tool list")
        with self._transaction() as db:
            db.execute("INSERT OR REPLACE INTO skill_tools VALUES (?, ?)",
                       (member.casefold(), self.encrypt(enabled)))
            self._audit(db, "skill_tools.updated", member)

    def recover(self):
        """Close orphaned work. Runtime streams and suspended actions cannot be replayed safely."""
        with self._transaction() as db:
            tasks = db.execute("""SELECT member, task, role, body FROM tasks
                WHERE state IN ('starting','running','working','submitted','waiting_confirmation','input_required','closing')
                """).fetchall()
            for member, task_id, role, body in tasks:
                if role == "requester" and self.decrypt(body).get("sync_pending"):
                    continue
                key = member, task_id, role
                db.execute("UPDATE tasks SET state='interrupted', updated_at=? WHERE member=? AND task=? AND role=?",
                           (time.time(), *key))
                self._audit(db, "task.interrupted", key[1])
            ids = db.execute("SELECT id FROM confirm_requests WHERE state IN ('pending','decided')").fetchall()
            for (request_id,) in ids:
                db.execute("UPDATE confirm_requests SET state='interrupted' WHERE id=?", (request_id,))
                self._audit(db, "confirmation.interrupted", request_id)

    def _save_task(self, db, member, task_id, role, state, body):
        changed = db.execute("""INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (member, task, role) DO UPDATE
            SET state=excluded.state, body=excluded.body, updated_at=excluded.updated_at
            WHERE (tasks.state NOT IN ('closed','canceled') OR excluded.state IN ('closed','canceled'))
              AND (excluded.state NOT IN ('submitted','working','waiting_confirmation')
                   OR tasks.state NOT IN ('completed','failed','interrupted','expired','input_required'))""",
                             (member, task_id, role, state, self.encrypt(body), time.time())).rowcount
        if changed:
            self._audit(db, f"task.{state}", task_id)

    def save_task(self, member, task_id, role, state, body):
        with self._transaction() as db:
            self._save_task(db, member, task_id, role, state, body)

    def member_tasks(self, member, task_id=None, *, role=None):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT task,role,state,body,updated_at FROM tasks WHERE member=?
                AND (? IS NULL OR task=?) AND (? IS NULL OR role=?) ORDER BY updated_at DESC, rowid""",
                              (member, task_id, task_id, role, role)).fetchall()
        return [{**self.decrypt(body), "id": task, "role": task_role, "state": state, "updated_at": updated}
                for task, task_role, state, body, updated in rows]

    def task_messages(self, member, task_id):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT direction,body FROM messages WHERE member=? AND task=? ORDER BY rowid",
                              (member, task_id)).fetchall()
        return [(direction, self.decrypt(body)) for direction, body in rows]

    def message_page(self, member, task_id, before, limit):
        """Newest first, including one lookahead row for Web history pagination."""
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT rowid,direction,body FROM messages
                WHERE member=? AND task=? AND (? IS NULL OR rowid < ?)
                ORDER BY rowid DESC LIMIT ?""", (member, task_id, before, before, limit + 1)).fetchall()
        return [(key, direction, self.decrypt(body)) for key, direction, body in rows]

    @staticmethod
    def _message_key(member, direction, message):
        return member, direction, message["from"]["owner"], message["id"]

    def _reserve_message(self, db, member, direction, message):
        key = self._message_key(member, direction, message)
        raw = json.dumps(message, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        digest = sha256(raw).digest()
        row = db.execute("""SELECT fingerprint, receipt FROM messages
            WHERE member=? AND direction=? AND sender=? AND id=?""", key).fetchone()
        if row:
            if not hmac.compare_digest(row[0], digest):
                self._audit(db, "message.conflict", message["id"])
                return False, {"error": "message_conflict"}
            receipt = self.decrypt(row[1]) if row[1] else {"error": "outcome_unknown"}
            return False, receipt
        db.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                   (*key, message["task"], digest, self.encrypt(message)))
        self._audit(db, f"message.{direction}", message["id"])
        return True, None

    def reserve_message(self, member, direction, message, *, task=None, expected_task_state=None):
        with self._transaction() as db:
            if expected_task_state is not None:
                row = db.execute("SELECT state FROM tasks WHERE member=? AND task=? AND role='requester'",
                                 (member, message["task"])).fetchone()
                if row != (expected_task_state,):
                    raise ValueError("Task is no longer awaiting input")
            fresh, receipt = self._reserve_message(db, member, direction, message)
            if fresh and task is not None:
                self._save_task(db, member, message["task"], "requester", "starting", task)
            return fresh, receipt

    def record_receipt(self, member, direction, message, receipt, *, task=None, reply=None, preserve_result=False):
        with self._transaction() as db:
            if reply is not None:
                self._reserve_message(db, member, "in", reply)
            db.execute("""UPDATE messages SET receipt=?
                WHERE member=? AND direction=? AND sender=? AND id=?""",
                       (self.encrypt(receipt), *self._message_key(member, direction, message)))
            self._audit(db, "message.receipt", message["id"])
            if task is not None:
                state, body = task
                if preserve_result:
                    row = db.execute("SELECT body FROM tasks WHERE member=? AND task=? AND role='requester'",
                                     (member, message["task"])).fetchone()
                    if row and self.decrypt(row[0]).get("result_request_id") == message["id"]:
                        return
                self._save_task(db, member, message["task"], "requester", state, body)

    def accept_result(self, member, message, *, result, state):
        """Atomically deduplicate a result, advance the cursor, and update the task."""
        task = message["task"]
        with self._transaction() as db:
            row = db.execute("SELECT state,body FROM tasks WHERE member=? AND task=? AND role='requester'",
                             (member, task)).fetchone()
            if row is None:
                return "not_found"
            body = self.decrypt(row[1])
            if row[0] in ("canceled", "closed") or body.get("close_started"):
                return "duplicate"
            previous = body.get("last_seq_in")
            if previous is None:
                # Earlier releases stored verified replies but had no explicit cursor.
                rows = db.execute("""SELECT body FROM messages
                    WHERE member=? AND task=? AND direction='in' AND sender=?""",
                                  (member, task, message["from"]["owner"])).fetchall()
                seqs = {self.decrypt(item[0]).get("seq") for item in rows}
                previous = 0
                while previous + 1 in seqs:
                    previous += 1
            if message["seq"] != previous + 1 and not db.execute(
                "SELECT 1 FROM messages WHERE member=? AND direction=? AND sender=? AND id=?",
                self._message_key(member, "in", message),
            ).fetchone():
                return "sequence_gap"
            fresh, receipt = self._reserve_message(db, member, "in", message)
            if not fresh:
                return "message_conflict" if receipt.get("error") == "message_conflict" else "duplicate"
            receipt = {"receipt": "accepted"}
            db.execute("UPDATE messages SET receipt=? WHERE member=? AND direction=? AND sender=? AND id=?",
                       (self.encrypt(receipt), *self._message_key(member, "in", message)))
            body.update(result=result, result_request_id=message["reply_to"], last_seq_in=message["seq"],
                        sync_pending=body.get("sync_pending", False) and state == "input_required")
            self._save_task(db, member, task, "requester", state, body)
            return "accepted"

    def finish_sync(self, member, task, state):
        with self._transaction() as db:
            row = db.execute("SELECT state,body FROM tasks WHERE member=? AND task=? AND role='requester'",
                             (member, task)).fetchone()
            if row is None:
                return
            current, raw = row
            body = self.decrypt(raw)
            if body.get("sync_pending") and current in ("starting", "working", "submitted", "waiting_confirmation"):
                body["sync_pending"] = False
                self._save_task(db, member, task, "requester", state, body)

    def save_confirmation(self, card):
        with self._transaction() as db:
            db.execute("INSERT INTO confirm_requests VALUES (?, ?, 'pending', ?, NULL)",
                       (card["id"], card["task"], self.encrypt(card)))
            self._audit(db, "confirmation.pending", card["id"])

    def finish_confirmation(self, request_id, state, outcome=None, *, expected="pending"):
        with self._transaction() as db:
            record = self.encrypt(outcome) if outcome is not None else None
            changed = db.execute("""UPDATE confirm_requests SET state=?, outcome=COALESCE(?,outcome)
                WHERE id=? AND state=?""", (state, record, request_id, expected)).rowcount
            if changed:
                self._audit(db, f"confirmation.{state}", request_id)
            return bool(changed)
