"""Meter only active host streams, never owner wait or cross-Gateway latency."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import astuple
from datetime import datetime, timezone
import json
import time
from uuid import uuid4

from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.contract_adapter import external, text_parts
from opa_tool_common.collaboration import WORKER_PAUSE


class Limits:
    def __init__(self, store, policies):
        self.policies = policies
        self.store = store
        # Session-local evidence only. Never write a peer's text into host.sqlite3.
        self._followups = {}
        with store.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS usage(
                    id TEXT PRIMARY KEY, task TEXT, owner TEXT, day TEXT, tokens INTEGER, active_ms INTEGER);
                CREATE TABLE IF NOT EXISTS token_totals(
                    sid TEXT PRIMARY KEY, revision INTEGER, tokens INTEGER);
                CREATE TABLE IF NOT EXISTS missing_usage(task TEXT, owner TEXT, day TEXT);
                CREATE TABLE IF NOT EXISTS sent(
                    scope TEXT, task TEXT, agent TEXT, card TEXT, state TEXT, PRIMARY KEY(scope,task));
                CREATE TABLE IF NOT EXISTS forward_slots(scope TEXT, call_id TEXT PRIMARY KEY);
            """)

    @staticmethod
    def scope(ctx):
        return digest(ctx.identity, ctx.sid, ctx.turn.task if ctx.turn else None)

    def targets(self, ctx, args):
        scope = self.scope(ctx)
        task = args.get("task")
        if not task:
            return None
        return self.store.one("SELECT * FROM sent WHERE scope=? AND task=?", scope, task)

    def continuations(self, ctx, task=None):
        if "opa_send" not in ctx.options["tools"]:
            return {}
        now = time.time()
        for key, item in list(self._followups.items()):
            if item["expires"] <= now:
                del self._followups[key]
        scope = self.scope(ctx)
        targets = {}
        with self.store.transaction() as db:
            rows = db.execute("SELECT task,agent,card FROM sent WHERE scope=? AND state='input_required' "
                              "AND (? IS NULL OR task=?)", (scope, task, task))
            for key, agent, card in rows:
                if "/" not in agent:
                    continue  # Must be verified by a new task lookup first.
                target = targets[key] = {"to": agent, "profile_id": card}
                item = self._followups.get((scope, key))
                if item and (agent, card) == (item["to"], item["profile_id"]):
                    target["followup"] = deepcopy(item)
        return targets

    def claim(self, ctx, args):
        """Do not reuse a question after submission, even if the result is unknown."""
        scope, task = self.scope(ctx), args["task"]
        with self.store.transaction() as db:
            changed = db.execute("UPDATE sent SET state='dispatching' WHERE scope=? AND task=? "
                                 "AND agent=? AND card=? AND state='input_required'",
                                 (scope, task, args["to"], args["profile_id"]))
            if changed.rowcount != 1:
                raise PermissionError("stale continuation")
        self._followups.pop((scope, task), None)

    def close(self, ctx, args):
        scope = self.scope(ctx)
        with self.store.transaction() as db:
            db.execute("UPDATE sent SET state='closed' WHERE scope=? AND agent=? AND card=?",
                       (scope, args["to"], args["profile_id"]))
        for key, item in list(self._followups.items()):
            if key[0] == scope and (item["to"], item["profile_id"]) == (args["to"], args["profile_id"]):
                del self._followups[key]

    def remember(self, ctx, payload, *, request=None, page=None):
        if payload.get("status") == "failed" or not payload.get("task"):
            return
        scope = self.scope(ctx)
        state = payload.get("state") or {"needs_input": "input_required", "pending": "working",
                                          "replied": "completed"}[payload["status"]]
        with self.store.transaction() as db:
            old = db.execute("SELECT * FROM sent WHERE scope=? AND task=?", (scope, payload["task"])).fetchone()
            # An owner may read a different Session's history. Such a read must
            # never register the task as a send in this Session or policy scope.
            if "messages" in payload and not old:
                return
            if old and (old["agent"], old["card"]) != (payload["to"], payload["profile_id"]):
                # A pre-upgrade row uses (short name, card label). Rebind only on
                # a verified page in the same owner session for exactly that pair.
                directory = self.policies.directory
                if (ctx.turn or "messages" not in payload or not directory or "/" in old["agent"]
                        or directory.policy_target(old["agent"], old["card"]) !=
                        {"to": payload["to"], "profile_id": payload["profile_id"]}):
                    raise PermissionError("target changed")
                if page is None:
                    return  # History remains readable, but cannot grant a continuation.
                db.execute("UPDATE sent SET agent=?,card=? WHERE scope=? AND task=?",
                           (payload["to"], payload["profile_id"], scope, payload["task"]))
            if payload.get("conversation_state") == "closed" or old and old["state"] == "closed":
                state = "closed"
            elif old and old["state"] in ("completed", "failed", "rejected"):
                state = old["state"]
            db.execute("INSERT INTO sent VALUES (?,?,?,?,?) ON CONFLICT(scope,task) DO UPDATE SET "
                       "state=excluded.state", (scope, payload["task"], payload["to"], payload["profile_id"], state))
        key = scope, payload["task"]
        if state != "input_required":
            self._followups.pop(key, None)
            return
        expires = min(ctx.deadline, time.time() + 86400)
        if payload.get("status") == "needs_input":
            question, missing = payload.get("question", ""), payload.get("missing")
        elif page is not None and old and not ctx.turn:
            # Only an authenticated final page bound to the original send can
            # restore a late question. Never scan earlier messages for receipts.
            msg = page.payload["messages"][-1]["message"]
            question = external("\n".join(text_parts(msg["parts"])))
            request, missing = page.request_text, page.missing or None
            expires = min(expires, page.deadline)
        else:
            return
        self._followups.pop(key, None)
        if not request or not question.removeprefix("<opa-external>").removesuffix("</opa-external>").strip():
            return
        # Only owners without a recipient list may keep evidence without a match.
        # This records a question, not permission to send the answer.
        restricted = ctx.turn is not None or "send_scopes" in ctx.options
        if restricted and not self.policies.matching_scopes(ctx.options.get("send_scopes", []), payload):
            return
        evidence = {"question": question, "request": list(request)}
        if missing is not None:
            evidence["missing"] = [{"path": m["path"], "required": m["required"]} for m in missing]
        if len(json.dumps(evidence, ensure_ascii=False).encode()) <= 16384:
            self._followups[key] = dict(to=payload["to"], profile_id=payload["profile_id"],
                revision=uuid4().hex, expires=expires, evidence=evidence)

    def reserve_child(self, ctx, call_id):
        scope = self.scope(ctx)
        with self.store.transaction() as db:
            used = db.execute("SELECT count(*) FROM forward_slots WHERE scope=?", (scope,)).fetchone()[0]
            if used >= ctx.options["max_children"]:
                raise PermissionError("fan-out exhausted")
            db.execute("INSERT INTO forward_slots VALUES (?,?)", (scope, call_id))

    def remaining(self, ctx):
        limits = ctx.options.get("budget", {})
        owner = digest(*astuple(ctx.connection.principal)[:3])
        day = datetime.now(timezone.utc).date().isoformat()
        task = self.scope(ctx)
        token_limit, ms_limit = 2**60, 2**60
        for prefix, clause, args in (("task", "task=?", (task,)), ("daily", "owner=? AND day=?", (owner, day))):
            used = self.store.one("SELECT COALESCE(SUM(tokens),0), COALESCE(SUM(active_ms),0) FROM usage WHERE "
                                  + clause, *args)
            if prefix + "_tokens" in limits and self.store.one(
                    "SELECT 1 FROM missing_usage WHERE " + clause, *args):
                raise PermissionError("missing host token usage")
            token_limit = min(token_limit, limits.get(prefix + "_tokens", 2**60) - used[0])
            ms_limit = min(ms_limit, limits.get(prefix + "_ms", 2**60) - used[1])
        if token_limit <= 0 or ms_limit <= 0:
            raise PermissionError("execution budget exhausted")
        return owner, task, day, token_limit, ms_limit

    @asynccontextmanager
    async def meter(self, ctx, tc, *, waiting=False):
        if not ctx.turn:
            yield lambda _: None
            return
        owner, task, day, tokens_left, ms_left = self.remaining(ctx)
        started = time.monotonic()
        pause_start = None
        paused = 0
        reported = snapshot = None
        previous = self.store.one("SELECT revision,tokens FROM token_totals WHERE sid=?", ctx.sid)
        revision, baseline = tuple(previous) if previous else (0, 0)

        def observe(payload):
            nonlocal reported, snapshot, pause_start, paused
            if waiting and payload.get("event_type") == "chat.tool_update" and pause_start is None:
                pause_start = time.monotonic()
            if (pause_start is not None and payload.get("event_type") == "chat.client_tool_request"
                    and "opa_check" in (payload.get("client_tool") or {})):
                # Sibling calls sleep concurrently. Deduct the interval only once.
                paused = min(WORKER_PAUSE, time.monotonic() - pause_start)
            usage = payload.get("usage")
            total = usage.get("total_tokens") if isinstance(usage, dict) else None
            if payload.get("event_type") == "chat.usage_summary":
                summary = payload.get("session_usage") or {}
                if summary.get("session_id") != ctx.sid:
                    raise PermissionError("wrong usage source")
                version = summary.get("revision")
                if type(version) is not int or version < revision:
                    raise PermissionError("stale usage")
                # 0.2.11 sends session cumulative counters, including on a no-LLM permission resume.
                parts = [summary.get(k, {}) for k in ("main", "others")]
                counts = [x.get(k) for x in parts for k in ("input_tokens", "output_tokens")]
                if (all(type(n) is int and n >= 0 for n in counts)
                        and all(x.get("input_calls") == x.get("output_calls") == x.get("calls_total")
                                for x in parts)):
                    tokens = sum(counts)
                    if tokens < baseline or (version == revision and tokens != baseline):
                        raise PermissionError("inconsistent usage")
                    total = tokens - baseline
                    snapshot = (version, tokens)
            if type(total) is int and total >= 0:
                reported = max(reported or 0, total)
                if reported > tokens_left:
                    raise PermissionError("token budget exhausted")
        try:
            allowance = WORKER_PAUSE if waiting else 0
            async with asyncio.timeout(min(ms_left / 1000 + allowance, ctx.deadline - time.time())):
                yield observe
        finally:
            elapsed = max(1, round((time.monotonic() - started - paused) * 1000))
            with self.store.transaction() as db:
                if snapshot is not None:
                    db.execute("INSERT OR REPLACE INTO token_totals VALUES (?,?,?)", (ctx.sid, *snapshot))
                if reported is None and any(k.endswith("_tokens") for k in ctx.options.get("budget", {})):
                    db.execute("INSERT INTO missing_usage VALUES (?,?,?)", (task, owner, day))
                db.execute("INSERT INTO usage VALUES (?,?,?,?,?,?)",
                           (tc.call_id, task, owner, day, reported or 0, elapsed))
        if reported is None and any(k.endswith("_tokens") for k in ctx.options.get("budget", {})):
            raise PermissionError("missing host token usage")
        self.remaining(ctx)
