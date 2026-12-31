"""One SQLite writer per service. Transactions never span an await."""
import json
import sqlite3
from contextlib import contextmanager

from .ports import ConversationClosed
from .protocol import epoch, parts, timestamp, uid

TERMINAL = {"completed", "rejected", "failed"}


class Ledger:
    def __init__(self, store, *, codec=None):
        self.store = store
        self.codec = codec
        self.pending_changes = set()

    def open(self):
        self.db = sqlite3.connect(self.store.path)
        # Reuse the provisional table in place so a rollback can still read it.
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                existing = self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('opa_v2','opa_ledger')"
                ).fetchall()
                if len(existing) > 1:
                    raise ValueError("ambiguous collaboration tables")
                self._table = "opa_v2" if existing == [("opa_v2",)] else "opa_ledger"
                if not existing:
                    self.db.execute("""CREATE TABLE opa_ledger (
                        category TEXT, id TEXT, body BLOB NOT NULL, PRIMARY KEY(category,id))""")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._changed = set()
            yield
        # Publish only invalidations from committed writes, never approval contents.
        self.pending_changes.update(self._changed)

    def get(self, category, key):
        row = self.db.execute(f"SELECT body FROM {self._table} WHERE category=? AND id=?",
                              (category, json.dumps(key))).fetchone()
        return self.store.decrypt(row[0]) if row else None

    def rows(self, category):
        rows = self.db.execute(f"SELECT body FROM {self._table} WHERE category=? ORDER BY rowid",
                               (category,)).fetchall()
        return [self.store.decrypt(row[0]) for row in rows]

    def put(self, category, key, body):
        if category == "pending":
            self._changed.add(body["agent"])
        self.db.execute(f"""INSERT INTO {self._table} VALUES (?,?,?)
            ON CONFLICT(category,id) DO UPDATE SET body=excluded.body""",
                        (category, json.dumps(key), self.store.encrypt(body)))

    def delete(self, category, key):
        self.db.execute(f"DELETE FROM {self._table} WHERE category=? AND id=?",
                        (category, json.dumps(key)))

    def approval(self, task):
        return next((item for item in reversed(self.rows("pending"))
                     if item["type"] == "confirm" and item["task"] == task["task"]
                     and item["request_id"] == task["request"]["id"]), None)

    def disclose(self, task, msg, wire, required):
        """Caller holds the transaction that stores the signed message."""
        item = self.approval(task)
        if not item and not required:
            return msg
        if not item:
            raise PermissionError("owner confirmation required")
        outbound = dict(to=msg["to"], parts=msg["parts"])
        if msg["kind"] == "request":
            outbound["profile_id"] = msg["profile_id"]
        elif task["request"]["origin"] == "secretary":
            outbound["profile_id"] = task["request"]["from"]["profile_id"]
        if item.get("consumed_by") and not required and item["outbound"] != outbound:
            return msg
        if (item["state"] != "decided" or not item["result"]["approved"]
                or item.get("consumed_by") or item["expires"] <= wire.clock()
                or item["agent"] != msg["from"]["agent"] or "decided_at" not in item
                or wire.canonical(item["outbound"]) != wire.canonical(outbound)):
            raise PermissionError("fresh owner confirmation required")
        signed = wire.approved(msg, item)
        self.put("pending", item["interaction_id"], dict(item, consumed_by=msg["id"]))
        return signed

    def _save_card_names(self, task, request):
        # A reg_ ID cannot be converted back to the original wire name after restart.
        # Retain only immutable labels in the encrypted task, never a route or grant.
        if self.codec is None:
            return
        labels = (request["profile_id"], request["from"].get("profile_id"))
        names = {key: self.codec.name(key) for key in labels if key and key.startswith("reg_")}
        if names:
            task["card_names"] = names

    def reserve(self, ctx, args, wire, task_seconds, confirmation=False):
        target = args["to"]
        mapping = [ctx.agent, ctx.session, target, args["profile_id"]]
        relation = self.get("active", mapping)
        if not relation or relation["expires"] <= wire.clock():
            relation = dict(id=uid("cnv"), expires=wire.clock() + 86400)
            self.put("active", mapping, relation)
        if relation.get("closing"):
            raise ValueError("close pending")
        cid = relation["id"]
        label = dict(level="internal", forward="domain" if args.get("allow_forward", True) else "none")
        if "task" in args:
            task = self.get("out", [ctx.agent, args["task"]])
            if (not task or task["state"] != "input_required" or task["cid"] != cid
                    or task["parent"] != ctx.task or task["session"] != ctx.session
                    or task["target"] != target or task["role"] != ctx.role):
                raise PermissionError("task not awaiting this caller")
            if task["deadline"] <= wire.clock():
                raise ValueError("task expired")
            if "allow_forward" in args or "valid_until" in args:
                raise ValueError("continuation cannot change authorization or expiry")
        else:
            task = dict(task=uid("tsk"), session=ctx.session, agent=ctx.agent, target=target,
                        profile_id=args["profile_id"], role=ctx.role, cid=cid, parent=ctx.task, label=label, events=[],
                        requests=[], deadline=wire.clock() + task_seconds, note=args.get("note"))
        if ctx.role == "secretary":
            parent = self.get("in", ctx.task)["request"]
            task["deadline"] = min(task["deadline"], epoch(parent["task_deadline"]))
            task["label"]["level"] = parent["label"]["level"]
        fields = dict(profile_id=task["profile_id"], task=task["task"], parts=parts(args["parts"]), origin=ctx.role,
                      task_deadline=timestamp(task["deadline"]), label=task["label"])
        if ctx.role == "secretary":
            fields["source_profile"] = parent["profile_id"]
        if "valid_until" in args:
            fields["valid_until"] = args["valid_until"]
        request = wire.message(ctx.agent, target, cid, "request", len(task["requests"]) + 1, **fields)
        if ctx.role == "secretary":
            request = self.disclose(self.get("in", ctx.task), request, wire, confirmation)
        if ctx.role == "secretary":
            task["parent_request"] = ctx.request_id
            task["parent_call"] = ctx.call
        task["last_activity"] = wire.clock()
        self._save_card_names(task, request)
        task["requests"].append(request)
        task.pop("accepted_id", None)
        task["state"] = "submitted"
        self.put("out", [ctx.agent, task["task"]], task)
        return request

    def rejected_closed(self, msg):
        """A definite refusal never supersedes the last accepted request."""
        key = [msg["from"]["agent"], msg["task"]]
        task = self.get("out", key)
        if task["state"] != "submitted" or task["requests"][-1]["id"] != msg["id"]:
            return
        task["requests"].pop()
        if not task["requests"]:
            self.delete("out", key)
            return
        task.update(state="input_required", accepted_id=task["requests"][-1]["id"])
        self.put("out", key, task)

    def accept(self, msg, now, policy):
        cid, sender, agent = msg["conversation_id"], msg["from"]["agent"], msg["to"]
        relation = self.get("inbox", cid)
        if relation and (relation["sender"], relation["agent"]) != (sender, agent):
            raise PermissionError("conversation mismatch")
        if relation and relation.get("profile_id") != msg["profile_id"]:
            raise PermissionError("conversation profile mismatch")
        if relation and msg["kind"] == "request" and (relation["closed"] or relation["expires"] <= now):
            raise ConversationClosed("conversation_closed")
        if relation and policy and policy != (relation.get("version"), relation.get("generation")):
            raise PermissionError("policy changed")
        if relation and msg["kind"] == "request" and relation.get("source_profile") != msg["from"].get("profile_id"):
            raise PermissionError("sender profile changed")
        if not relation:
            relation = dict(version=policy[0] if policy else None, generation=policy[1] if policy else None,
                            profile_id=msg["profile_id"], source_profile=msg["from"].get("profile_id"),
                            cid=cid, sender=sender, agent=agent, session=uid("sec"),
                            expires=now + 86400, closed=False, role=msg.get("origin"))
        if msg["kind"] == "close":
            relation["closed"] = True
            self.put("inbox", cid, relation)
            self.stop_turns(cid)
            return dict(conversation_id=cid, conversation_state="closed")
        if relation["closed"] or relation["expires"] <= now or relation["role"] != msg["origin"]:
            raise PermissionError("inactive conversation")
        task = self.get("in", msg["task"])
        if task:
            old = task["request"]
            if (task["cid"] != cid or task["state"] != "input_required"
                    or msg["seq"] != old["seq"] + 1 or msg.get("label") != old.get("label")
                    or msg["task_deadline"] != old["task_deadline"]):
                raise ValueError("invalid continuation")
        elif msg["seq"] == 1:
            task = dict(cid=cid, task=msg["task"], events=[])
        else:
            raise ValueError("unknown task")
        self._save_card_names(task, msg)
        task.update(request=msg, state="working")
        self.put("inbox", cid, relation)
        self.put("in", task["task"], task)
        self.put("turn", turn_key(task), new_turn(task, "queued"))
        return dict(task_state="working")

    def recover(self, now, owner_seconds):
        """Upgrade pre-journal tasks conservatively. A missing turn cannot prove non-execution."""
        with self.transaction():
            incoming = self.rows("in")
            if self.codec is not None:
                for tasks in (incoming, self.rows("out")):
                    for task in tasks:
                        for key, name in task.get("card_names", {}).items():
                            if self.codec.remember(name) != key:
                                raise ValueError("inconsistent stored Profile ID")
            for task in incoming:
                if task["state"] not in TERMINAL and not self.get("turn", turn_key(task)):
                    status = "finished" if task["state"] == "input_required" else "unknown"
                    self.put("turn", turn_key(task), new_turn(task, status))
            for child in self.rows("child"):
                if child["state"] == "dispatching":
                    self.child_state(child["event"], "dispatching", "unknown")
            for item in self.rows("pending"):
                if item.get("delivery") == "queued":
                    turn = self.get("turn", [item["task"], item["request_id"]])
                    if not turn or turn["status"] in ("finished", "stopped"):
                        # An approved reply may already be committed before the host acknowledgement.
                        self.delivery(item["interaction_id"], "queued", "unknown" if item.get("consumed_by") else "failed")
                if item.get("delivery") == "dispatching":
                    self.put("pending", item["interaction_id"], dict(item, delivery="unknown"))
                if item["state"] == "pending" and "expires" not in item:
                    item["expires"] = now + owner_seconds
                    self.put("pending", item["interaction_id"], item)
                    task = self.get("in", item["task"])
                    if (item["type"] != "notice" and task and task["state"] == "working"
                            and task["request"]["id"] == item["request_id"]):
                        self.wait_for_owner(task, item)

    def delivery(self, interaction, expected, state):
        """CAS within the caller's transaction. An uncertain resume is never resubmitted."""
        item = self.get("pending", interaction)
        if not item or item["state"] != "decided" or item.get("delivery") != expected:
            return False
        self.put("pending", interaction, dict(item, delivery=state))
        return True

    def wait_for_owner(self, task, item):
        turn = self.get("turn", turn_key(task))
        task["state"] = "waiting"
        turn["interaction"] = item["interaction_id"]
        self.put("turn", turn_key(task), turn)
        self.put("in", task["task"], task)

    def stop_turns(self, cid):
        for turn in self.rows("turn"):
            if turn["cid"] == cid and turn["status"] not in ("finished", "stopped"):
                turn["status"] = "stopped"
                self.put("turn", [turn["task"], turn["request_id"]], turn)
        self.withdraw(cid)

    def claim(self, task, previous, now, generation):
        """CAS under BEGIN IMMEDIATE, including the request generation and relation."""
        key = turn_key(task)
        rel = self.get("inbox", task["cid"])
        if (self.get("in", task["task"]) != task or self.get("turn", key) != previous
                or task["state"] != "working" or rel["closed"] or rel["expires"] <= now
                or epoch(task["request"]["task_deadline"]) <= now
                or previous["status"] not in ("queued", "running", "unknown")):
            return None
        turn = dict(previous, status="running", claim=uid("claim"), generation=generation,
                    attempts=previous["attempts"] + 1, started=now)
        self.put("turn", key, turn)
        return turn

    def due(self, task, now):
        if epoch(task["request"]["task_deadline"]) <= now:
            return True
        if task["state"] == "waiting":
            turn = self.get("turn", turn_key(task))
            return self.get("pending", turn["interaction"])["expires"] <= now
        return False

    def finish(self, task, msg, now, claim, *, budget=False):
        """Commit a single transition for the current request, never a stale snapshot."""
        key = turn_key(task)
        current = self.get("in", task["task"])
        rel = self.get("inbox", task["cid"])
        turn = self.get("turn", key)
        timeout = msg.get("reason_code") == "timeout"
        if (current != task or task["state"] in TERMINAL or rel["closed"] or rel["expires"] <= now
                or not turn or turn["status"] == "stopped"
                or (timeout and not self.due(task, now))
                or (budget and task["state"] != "working")
                or (not timeout and not budget and (task["state"] != "working" or turn["status"] != "running"
                                     or turn["claim"] != claim
                                     or epoch(task["request"]["task_deadline"]) <= now))):
            raise PermissionError("stale task transition")
        if timeout and task["state"] == "waiting":
            item = self.get("pending", turn["interaction"])
            if item["expires"] <= now:
                self.put("pending", turn["interaction"], dict(item, state="expired"))
        task["events"].append(msg)
        task["state"] = state_for(msg)
        self.put("in", task["task"], task)
        self.put("turn", key, dict(turn, status="finished", result=msg["id"]))
        self.withdraw(task["cid"], task["task"])

    def withdraw(self, cid, task=None):
        for child in self.rows("child"):
            if child["cid"] == cid and (not task or child["parent"] == task):
                self.child_state(child["event"], "queued", "withdrawn")
        for item in self.rows("pending"):
            if item["cid"] != cid or (task and item["task"] != task):
                continue
            if item["state"] == "pending":
                self.put("pending", item["interaction_id"], dict(item, state="withdrawn"))
            elif item.get("delivery") == "queued" and not item.get("consumed_by"):
                self.put("pending", item["interaction_id"], dict(item, delivery="failed"))

    def result(self, msg, now):
        key = [msg["to"], msg["task"]]
        task = self.get("out", key)
        if (not task or task.get("profile_id") != msg["profile_id"] or task["target"] != msg["from"]["agent"]
                or task["cid"] != msg["conversation_id"]):
            raise PermissionError("unexpected peer")
        seq = msg["seq"]
        if seq <= len(task["events"]):
            if task["events"][seq - 1] != msg:
                raise ValueError("conflicting result")
            return
        # A deadline may expire after an input_required update for the same request.
        after_question = (task["state"] == "input_required" and msg["kind"] == "event"
                          and msg["reason_code"] == "timeout")
        if (seq != len(task["events"]) + 1 or (seq != len(task["requests"]) and not after_question)
                or task["requests"][-1]["id"] != msg["reply_to"]
                or task["state"] in TERMINAL):
            raise PermissionError("unexpected round")
        task["events"].append(msg)
        task["state"] = state_for(msg)
        task["last_activity"] = now
        task["accepted_id"] = msg["reply_to"]
        self.put("out", key, task)
        if task["parent"]:
            parent = self.get("in", task["parent"])
            if (parent and parent["state"] in ("working", "waiting")
                    and task.get("parent_request") == parent["request"]["id"]
                    and not self.get("inbox", parent["cid"])["closed"]):
                self.put("child", msg["id"], dict(parent=task["parent"], task=task["task"], cid=parent["cid"],
                    request_id=task.get("parent_request"), call=task.get("parent_call"), event=msg, state="queued"))

    def child_state(self, event, expected, state):
        row = self.get("child", event["id"])
        if row and row["state"] == expected:
            self.put("child", event["id"], dict(row, state=state))
            return True
        return False

    def cleanup(self, now, retention):
        """Retire whole closed conversations, retaining still-valid deduplication keys."""
        cutoff = now - retention
        with self.transaction():
            closed = {r["cid"] for r in self.rows("inbox") if r.get("released") and r["expires"] <= cutoff}
            for row in self.rows("received"):
                if epoch(row["msg"]["valid_until"]) > now:
                    closed.discard(row["msg"]["conversation_id"])
            tasks = {t["task"] for t in self.rows("in") if t["cid"] in closed}
            retained = {t["task"] for t in self.rows("in")} - tasks
            outbound = self.rows("out")
            expired = {t["cid"] for t in outbound}
            for task in outbound:
                if (task["deadline"] > cutoff or task.get("parent") in retained
                        or any(epoch(m["valid_until"]) > now for m in task["requests"])):
                    expired.discard(task["cid"])
            for rel in self.rows("active"):
                if rel["expires"] > now:
                    expired.discard(rel["id"])
            ids = closed | expired
            for rel in self.rows("inbox"):
                if rel["cid"] not in closed:
                    continue
                key = [rel["agent"], rel["session"]]
                native = self.get("native", key)
                if native:
                    for kind, locator in (("native", key), ("native_id", native["session"])):
                        self.delete(kind, locator)
            for category in ("daily", "ended", "call", "inbox", "received", "pending", "in", "turn", "out", "child",
                             "reply_call", "active", "closed", "meter", "usage"):
                if category not in ("daily", "ended", "call") and not ids:
                    break
                rows = self.db.execute(f"SELECT id,body FROM {self._table} WHERE category=?", (category,)).fetchall()
                for raw, data in rows:
                    key, row = json.loads(raw), self.store.decrypt(data)
                    if category == "daily":
                        remove = (key[1] + 1) * 86400 <= cutoff
                    elif category == "ended":
                        remove = row["at"] <= cutoff
                    elif category in ("usage", "meter", "reply_call"):
                        remove = (key if category == "usage" else key[0 if category == "meter" else 2]) in tasks
                    elif category == "closed":
                        remove = key in expired
                    elif category == "active":
                        remove = row["id"] in expired and row["expires"] <= now
                    elif category == "call":
                        remove = (row["message"]["conversation_id"] in expired if "message" in row
                                  else row["at"] <= cutoff)
                    elif category == "received":
                        remove = row["msg"]["conversation_id"] in closed
                    else:
                        remove = row["cid"] in (expired if category == "out" else closed)
                    if remove:
                        self.db.execute(f"DELETE FROM {self._table} WHERE category=? AND id=?", (category, raw))


def state_for(msg):
    return {"reply": "completed", "update": "input_required", "event": msg.get("outcome")}[msg["kind"]]


def turn_key(task):
    return [task["task"], task["request"]["id"]]


def new_turn(task, status):
    return dict(cid=task["cid"], task=task["task"], request_id=task["request"]["id"],
                status=status, attempts=0, claim=None)
