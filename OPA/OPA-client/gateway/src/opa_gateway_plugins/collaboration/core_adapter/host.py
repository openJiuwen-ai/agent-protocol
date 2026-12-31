"""Service Host callbacks. Bind the Core logical secretary session to the actual Work session."""
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import logging
import time

from .. import contracts as api
from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.extended.schema import normalized
from ..session_runtime import Reception, timestamp

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Turn:
    original: object
    ref: api.TurnRef
    active: api.ActiveConnection
    sender: dict
    forwardable: bool

    def bind(self, tc):
        if tc.role != "secretary" or self.ref != tc.turn or self.active != tc.connection:
            raise PermissionError("wrong secretary turn")
        return replace(self.original, call=tc.call_id)


class CoreHost:
    def __init__(self, adapter, sessions):
        self.adapter, self.sessions = adapter, sessions
        self.store = sessions.store
        self.turns = {}
        self.authorization = ContextVar("opa_core_outbound", default=None)
        with self.store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS core_sessions(
                id TEXT PRIMARY KEY, conversation TEXT UNIQUE, card TEXT, sid TEXT, deadline REAL)""")

    def locator(self, address, logical):
        return digest("core_session", address, logical)

    def _session(self, address, logical):
        if address != self.adapter.address:
            raise PermissionError("wrong agent")
        row = self.store.one("SELECT * FROM core_sessions WHERE id=?", self.locator(address, logical))
        if row:
            return api.SessionRef(org=self.adapter.directory.domain, agent=self.adapter.agent,
                card_name=row["card"], conversation_id=row["conversation"], session=row["sid"])

    def authorize(self, ctx, target, content):
        """Core rechecks the exact operation admitted by Actions, including post-wait checks."""
        self.adapter.check_active()
        if self.authorization.get() != (ctx, target, digest(normalized(content))):
            return False
        # A matching Hook call does not itself authorize disclosure. The Core ledger
        # must consume the exact owner confirmation at commit. Close has no content.
        return "confirm" if content is not None else True

    def _expired_wait(self, ctx, sender, session, row):
        """Require the same verified request, expired interaction and committed timeout."""
        db = self.adapter.core.db
        mid, cid = row["message"], session.conversation_id
        if row["turn"] != digest(self.locator(ctx.agent, ctx.session), mid):
            return False
        received = db.get("received", [sender, mid])
        req = received and received["msg"]
        if (not req or req["id"] != mid or req["kind"] != "request" or req["to"] != ctx.agent
                or req["conversation_id"] != cid or req["profile_id"] != ctx.profile_id
                or digest(self.adapter.directory.incoming(req)) != row["fingerprint"]):
            return False
        task = db.get("in", req["task"])
        turn = db.get("turn", [req["task"], mid])
        if (not task or task["request"] != req or task["state"] != "failed" or not task["events"]
                or task["cid"] != cid or task["task"] != req["task"]
                or not turn or turn["status"] != "finished" or not turn.get("interaction")
                or turn["cid"] != cid or turn["task"] != req["task"] or turn["request_id"] != mid):
            return False
        event = task["events"][-1]
        item = db.get("pending", turn["interaction"])
        return bool(item and item["state"] == "expired" and item["type"] in ("ask", "confirm", "native")
                    and item["interaction_id"] == turn["interaction"] and item["session"] == ctx.session
                    and item["agent"] == ctx.agent and item["profile_id"] == ctx.profile_id
                    and item["cid"] == cid and item["task"] == req["task"] and item["request_id"] == mid
                    and not item.get("result") and not item.get("consumed_by")
                    and event["conversation_id"] == cid and event["task"] == req["task"]
                    and event["id"] == turn.get("result") and event["reply_to"] == mid
                    and event["kind"] == "event" and event.get("outcome") == "failed"
                    and event.get("reason_code") == "timeout")

    async def run(self, ctx, message):
        return await self._execute(ctx, message)

    async def _execute(self, ctx, message, child=None):
        active = self.adapter.check_active()
        if (ctx.source != "e2a" or ctx.role != "secretary" or ctx.agent != self.adapter.address
                or ctx.connection != active.source.connection_id or not ctx.claim or not ctx.session
                or ctx.task != message["task"] or ctx.request_id != message["id"]
                or ctx.agent != message["to"] or ctx.profile_id != message["profile_id"]):
            raise PermissionError("unbound Core request")
        directory = self.adapter.directory
        data = directory.incoming(message)
        sender = message["from"]
        caller = {"to": sender["agent"]}
        if "profile_id" in sender:
            caller["profile_id"] = sender["profile_id"]
        request = Reception(origin=data["origin"], message=data, permitted_targets=frozenset(ctx.targets or ()),
                            caller=caller, child_event=child)
        policy = await self.sessions.current_policy(principal=active.principal, card_name=data["cardName"])
        binding = api.ConversationBinding(principal=active.principal, policy_ref=policy.policy_ref,
            card_name=data["cardName"], conversation_id=data["conversation_id"])
        key = self.locator(ctx.agent, ctx.session)
        saved = self.store.one("SELECT * FROM core_sessions WHERE id=?", key)
        if child and not saved:
            raise PermissionError("parent Work session unavailable")
        if saved and (saved["conversation"] != binding.conversation_id or saved["card"] != binding.card_name):
            raise PermissionError("Core session rebound")
        # Core does not expose its inbox expiry. Cap at 24 h from first verified creation, never renew.
        end = saved["deadline"] if saved else min(time.time(), timestamp(data["created_at"])) + 86400
        guard = api.ExecutionGuard(connection=active, policy=policy,
                                   conversation_expires_at=datetime.fromtimestamp(end, timezone.utc))
        session = await self.sessions.open_secretary(binding, request, guard=guard)
        sid = session.session
        if (saved and saved["sid"] != sid) or sid in self.turns:
            raise PermissionError("busy or replaced reception")
        if not saved:
            with self.store.transaction() as db:
                db.execute("INSERT INTO core_sessions VALUES(?,?,?,?,?)",
                           (key, binding.conversation_id, binding.card_name, sid, end))
        receipt = child["id"] if child else ctx.request_id
        ref = api.TurnRef(turn_id=digest(key, receipt), conversation_id=binding.conversation_id,
                          card_name=binding.card_name, task=ctx.task, message_id=ctx.request_id, origin=request.origin)
        forwardable = not child and request.origin == "owner" and message.get("label", {}).get("forward") == "domain"
        self.turns[sid] = Turn(ctx, ref, active, dict(message["from"]), forwardable)
        state = None

        def expired(row):
            return self._expired_wait(ctx, message["from"]["agent"], session, row)

        try:
            # A previous process may have stopped between Core's timeout and the host drain.
            if saved and await self.sessions.finish_expired_wait(session, active, expired):
                restored = await self.sessions.open_secretary(binding, request, guard=guard)
                if restored != session:
                    raise PermissionError("secretary changed after cleanup")
            handle = await self.sessions.submit_turn(session, request, turn_id=ref.turn_id, guard=guard)
            try:
                state = await handle.wait_finished()
            except asyncio.CancelledError:
                handle.work.cancel()
                await asyncio.gather(handle.work, return_exceptions=True)
                try:
                    await self.sessions.finish_expired_wait(session, active, expired)
                except Exception as exc:
                    # Preserve cancellation and the unresolved guard until a confirmed drain.
                    log.warning("OPA secretary cleanup deferred (%s)", type(exc).__name__)
                raise
            if state == "unknown":
                raise ConnectionError("host outcome unknown")
            if state != "ended":
                raise PermissionError("secretary execution failed")
        finally:
            self.turns.pop(sid, None)
            # The last dispatch can stop while its Web approval is still pending.
            # Refresh after the turn state is durable, not only when the card was created.
            if state != "ended":
                await self.adapter.notify()

    async def interrupted_wait(self, item):
        """Classify an unconsumed decision without ever reconstructing a host call."""
        if (not item or item.get("type") == "notice" or item.get("agent") != self.adapter.address
                or item.get("consumed_by") or item.get("delivery") not in (None, "queued")):
            return None
        logical, message = item.get("session"), item.get("request_id")
        if not logical or not message or not item.get("cid"):
            return "unknown"
        ref = self._session(item["agent"], logical)
        if not ref or ref.conversation_id != item["cid"]:
            return "unknown"
        turn = self.adapter.core.db.get("turn", [item["task"], message])
        message = (turn or {}).get("child_event", message)
        turn_id = digest(self.locator(item["agent"], logical), message)
        state = await self.sessions.inspect_turn(ref, turn_id=turn_id, message_id=message)
        if state == "running":
            return None
        if state in ("ended", "failed"):
            return "failed"
        return "unknown"

    async def close(self, agent, session):
        ref = self._session(agent, session)
        if ref:
            await self.sessions.close_secretary(ref, "core_closed")
            await self.adapter.notify()

    async def recover(self, ctx, request, checkpoint):
        # A child result may have reached the host. Never replay the parent request.
        if checkpoint.get("child_event"):
            return "unknown"
        # A saved session is not proof that a native interruption is still live.
        ref = self._session(ctx.agent, ctx.session)
        if ref and ref.conversation_id == request["conversation_id"]:
            state = await self.sessions.inspect_turn(ref,
                turn_id=digest(self.locator(ctx.agent, ctx.session), ctx.request_id), message_id=ctx.request_id)
            if state == "not_started" and not checkpoint.get("interaction"):
                return "not_started"
            if state in ("failed", "ended") and checkpoint.get("interaction"):
                item = self.adapter.core.db.get("pending", checkpoint["interaction"])
                if (item and item.get("state") == "decided" and item.get("agent") == ctx.agent
                        and item.get("cid") == request["conversation_id"]
                        and item.get("session") == ctx.session and item.get("request_id") == ctx.request_id
                        and item.get("task") == ctx.task and item.get("delivery") == "queued"
                        and await self.interrupted_wait(item) == "failed"):
                    return "unavailable"
        return "unknown"

    async def followup(self, ctx, event):
        """Admit only the child delivery claimed by Core for this parked parent."""
        self.adapter.check_active()
        db = self.adapter.core.db
        task = self.adapter.core._round(ctx)
        child = db.get("child", event["id"])
        turn = db.get("turn", [ctx.task, ctx.request_id])
        if (not task or not child or not turn or not ctx.claim or turn["claim"] != ctx.claim
                or turn.get("child_event") != event["id"] or child["state"] != "dispatching"
                or child["parent"] != ctx.task or child["task"] != event["task"]
                or child["cid"] != task["cid"] or child["request_id"] != ctx.request_id
                or child["event"] != event):
            raise PermissionError("unverified child delivery")
        return await self._execute(replace(ctx, targets=()), task["request"], child=event)
