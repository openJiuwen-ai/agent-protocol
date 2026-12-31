"""Service callback port. One host session per verified reception, one execution per turn."""
import asyncio
from contextlib import aclosing
from dataclasses import astuple, dataclass
from datetime import datetime
from inspect import isawaitable
import json
import logging
import time

from . import contracts as api
from opa_tool_common.collaboration.bindings import digest
from .bridge import Execution, envelope
from opa_tool_common.collaboration.contract_adapter import external
from .extended.actions import scope_for
from opa_tool_common.collaboration.extended.schema import checked_parts, display

log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class Reception(api.VerifiedRequest):
    """A request already accepted by Core before it was queued for this secretary."""
    # Constructed from host.run's verified claim, never from a wire field or tool argument.
    permitted_targets: frozenset[str | tuple[str, str]]
    caller: dict | None = None
    child_event: dict | None = None


@dataclass
class TurnHandle:
    work: asyncio.Task

    async def wait_finished(self):
        return await asyncio.shield(self.work)


def timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        raise ValueError("missing timezone")
    return value.timestamp()


class SessionRuntime:
    def __init__(self, hook, verify_connection, verify_isolation, active_connection):
        self.hook, self.store = hook, hook.store
        self.verify_connection, self.verify_isolation = verify_connection, verify_isolation
        self.active_connection = active_connection
        self.reserve = None
        self.creating = asyncio.Lock()
        self.running = {}
        self.loaded = set()

    async def _check_isolation(self, binding, root, guard):
        result = self.verify_isolation(binding, root, guard)
        if isawaitable(result):
            result = await result
        if result is not True:
            raise PermissionError("secretary isolation not verified")
        self.verify_connection(guard.connection)

    async def current_policy(self, *, principal, card_name):
        return self.hook.policies.profile(principal, card_name)[0]

    def _resolve(self, binding, request, guard, *, admitting=True):
        principal = binding.principal
        msg = request.message
        self.verify_connection(guard.connection)
        policy, config = self.hook.policies.profile(principal, binding.card_name)
        sender = msg["from"]["agent"]
        deadline = timestamp(guard.conversation_expires_at)
        now = time.time()
        # Core checks valid_until on receipt, possibly long before the turn can run.
        # For a direct handoff check freshness at admission, never on resume.
        if admitting and not isinstance(request, Reception) and timestamp(msg["valid_until"]) <= now:
            raise PermissionError("expired incoming message")
        if (guard.connection.principal != principal or guard.policy != policy
                or policy.policy_ref != binding.policy_ref or not binding.conversation_id
                or msg["conversation_id"] != binding.conversation_id or msg["cardName"] != binding.card_name
                or msg["to"] != f"{principal.agent}/{self.hook.policies.config['service_name']}@{principal.org}"
                or msg["origin"] != request.origin or request.origin not in ("owner", "secretary") or msg["kind"] != "request"
                or not all((msg["id"], msg["task"], sender, msg["from"]["owner"]))
                or not now < deadline <= now + 86400
                or timestamp(msg["task_deadline"]) <= now):
            raise PermissionError("invalid reception scope")
        checked_parts(msg["parts"])
        card = msg["from"].get("cardName")
        if ((request.origin == "secretary" and (not isinstance(card, str) or not card.strip()))
                or (request.origin == "owner" and card is not None)):
            raise PermissionError("invalid caller profile")
        key = digest(principal.org, principal.agent, binding.conversation_id)
        identity = digest(key, astuple(principal), sender, msg["from"]["owner"], binding.card_name,
                          astuple(policy), config)
        identity = digest(identity, self.hook.plugin, request.origin, msg["from"].get("cardName"))
        return key, identity, deadline, config

    async def _rpc(self, connection, method, sid=None, **params):
        self.verify_connection(connection)
        response = await self.hook.client.send_request(
            envelope(method, connection.principal.username, sid, **params), timeout=20)
        self.verify_connection(connection)
        if not response.ok:
            raise RuntimeError("host rejected " + method)
        return response.payload

    async def open_secretary(self, binding, request, *, guard):
        async with self.creating:
            key, identity, deadline, _ = self._resolve(binding, request, guard)
            row = self.store.one("SELECT * FROM sessions WHERE key=?", key)
            root = self.store.root / ("workspace-" + key)
            if root.is_symlink() or (row and (row["state"] != "open" or row["identity"] != identity
                                               or row["deadline"] != deadline or not root.is_dir())):
                raise PermissionError("inactive or mismatched reception")
            root.mkdir(mode=0o700, exist_ok=True)
            c = guard.connection
            await self._check_isolation(binding, root, guard)
            if not row:
                # Without project_dir, 0.2.11 creates a private Work project on
                # the Agent Server. Controlled secretary_* files stay on Gateway.
                location = {} if self.hook.bindings.remote else {"project_dir": str(root)}
                project = await self._rpc(c, "project.create", name="OPA-" + key[:16],
                                          work_mode="work", **location)
                directory = project["project_dir"] if self.hook.bindings.remote else str(root)
                if not directory or project.get("restored"):
                    raise PermissionError("unexpected secretary workspace")
                data = await self._rpc(c, "session.create", create_token="opa-" + key,
                                       cwd=directory, project_id=project["project_id"], project_dir=directory,
                                       persist_session=True, mode="agent.work.normal", work_mode="work",
                                       plugin_names=[self.hook.plugin])
                sid = data["session_id"]
                if not sid or data.get("persist_session") is not True:
                    raise RuntimeError("persistent host session required")
                if self.reserve:
                    self.reserve(sid, project["project_id"])
                with self.store.transaction() as db:
                    if db.execute("SELECT 1 FROM owners WHERE sid=?", (sid,)).fetchone():
                        raise PermissionError("session already assigned to owner")
                    db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
                               (key, identity, sid, project["project_id"], deadline, "open",
                                digest(key, binding.card_name)))
            else:
                sid = row["sid"]
                if sid not in self.loaded:
                    restored = await self._rpc(c, "session.switch", sid, session_id=sid, mode="agent.work.normal")
                    if restored.get("session_id") != sid:
                        raise PermissionError("host switched to a different secretary")
            if self._resolve(binding, request, guard, admitting=False)[1] != identity:
                raise PermissionError("profile changed while creating session")
            self.loaded.add(sid)
            return api.SessionRef(org=c.principal.org, agent=c.principal.agent, card_name=binding.card_name,
                                  conversation_id=binding.conversation_id, session=sid)

    async def submit_turn(self, session, request, *, turn_id, guard):
        sid, msg = session.session, request.message
        if sid not in self.loaded or not turn_id or sid in self.running or session.role != "secretary":
            raise PermissionError("invalid or busy secretary")
        binding = api.ConversationBinding(principal=guard.connection.principal,
                    card_name=session.card_name, conversation_id=session.conversation_id,
                    policy_ref=guard.policy.policy_ref)
        key, identity, deadline, profile = self._resolve(binding, request, guard)

        child = getattr(request, "child_event", None)
        receipt = child["id"] if child else msg["id"]
        message_digest = digest(msg, child)

        def verify():
            if digest(request.message, getattr(request, "child_event", None)) != message_digest:
                raise PermissionError("request changed after admission")
            row = self.store.one("SELECT * FROM sessions WHERE sid=? AND key=?", sid, key)
            if (not row or row["state"] != "open" or row["identity"] != identity or row["deadline"] != deadline
                    or session.org != binding.principal.org or session.agent != binding.principal.agent
                    or self._resolve(binding, request, guard, admitting=False)[1] != identity):
                raise PermissionError("invalid turn scope")

        verify()
        root = self.store.root / ("workspace-" + key)
        if root.is_symlink() or not root.is_dir():
            raise PermissionError("workspace unavailable")
        await self._check_isolation(binding, root, guard)
        verify()
        turn = api.TurnRef(turn_id=turn_id, conversation_id=session.conversation_id,
                           card_name=session.card_name, task=msg["task"], message_id=msg["id"], origin=request.origin)
        options = scope_for(profile, msg, root=root, deadline=deadline,
                            permitted_targets=getattr(request, "permitted_targets", None),
                            directory=self.hook.policies.directory, caller=getattr(request, "caller", None))
        options["reply_context"] = self.hook.actions.replies.bind(sid, identity, turn, msg)
        from ..workspace import attach, summary
        attach(options, binding.principal, turn, msg["from"]["agent"])
        if child:
            result = {k: child[k] for k in ("task", "kind", "outcome", "parts", "reason_code") if k in child}
            query = "已委派的子任务返回结果。请继续处理原委托。\n" + external(json.dumps(result, ensure_ascii=False))
        else:
            query = display(msg["parts"])
        # The caller and its card come from the verified request, never from the text.
        contact = options["caller"]
        query = ("本轮委托方（仅用于核对外发目标）" + external(json.dumps(contact, ensure_ascii=False))
                 + "\n委托内容\n" + query)
        if "catalog" in options:
            query = ("本轮可用资源摘要\n" + json.dumps(summary(options["catalog"]), ensure_ascii=False) + "\n" + query)
        options["segment"] = self.hook.bindings._mac(
            ["segment", sid, identity, turn.task, options.get("catalog", {}).get("version")])
        query = "[opa-segment:" + options["segment"] + "]\n" + query
        ctx = Execution(guard.connection, sid, identity, min(deadline, timestamp(msg["task_deadline"])),
                        turn, msg["from"]["agent"], profile.get("guide", ""), options)
        env = envelope("chat.send", binding.principal.username, sid, mode="agent.work.normal",
                       work_mode="work", source="opa_secretary", enable_memory=False, query=query)
        with self.store.transaction() as db:
            if db.execute("SELECT 1 FROM turns WHERE sid=? AND (turn=? OR message=? OR state IN ('running','unknown'))",
                          (sid, turn_id, receipt)).fetchone():
                raise PermissionError("duplicate or unresolved turn")
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?)", (sid, turn_id, receipt, digest(child or msg), "running"))
        work = asyncio.create_task(self._run(ctx, env, verify))
        self.running[sid] = work
        return TurnHandle(work)

    async def _run(self, ctx, env, verify):
        state = "unknown"
        try:
            async with asyncio.timeout_at(asyncio.get_running_loop().time() + ctx.deadline - time.time()):
                async with aclosing(self.hook.stream(ctx, env, verify)) as stream:
                    async for _ in stream:
                        pass
            state = "ended"
        except (PermissionError, ValueError):
            state = "failed"
        except (Exception, asyncio.CancelledError) as exc:
            log.warning("OPA turn status unknown (%s)", type(exc).__name__)
        finally:
            self.running.pop(ctx.sid, None)
            with self.store.transaction() as db:
                db.execute("UPDATE turns SET state=? WHERE sid=? AND turn=?", (state, ctx.sid, ctx.turn.turn_id))
        return state

    def _check_ref(self, session):
        key = digest(session.org, session.agent, session.conversation_id)
        if session.role != "secretary" or not self.store.one(
                "SELECT 1 FROM sessions WHERE key=? AND sid=? AND ref=?", key, session.session,
                digest(key, session.card_name)):
            raise PermissionError("wrong session reference")
        return key

    async def inspect_turn(self, session, *, turn_id, message_id):
        self._check_ref(session)
        row = self.store.one("SELECT * FROM turns WHERE sid=? AND turn=?", session.session, turn_id)
        if not row:
            return "not_started"
        if row["message"] != message_id or (row["state"] == "running" and session.session not in self.running):
            return "unknown"
        return row["state"]

    async def finish_expired_wait(self, session, connection, expired):
        """Retire only a proven expired wait. Never replay it or remove its deduplication key."""
        sid = session.session
        row = self.store.one("SELECT * FROM turns WHERE sid=? AND state IN ('running','unknown')", sid)
        if not row or sid in self.running or not expired(row):
            return False
        self._check_ref(session)
        if sid not in self.loaded:
            raise PermissionError("secretary not loaded")
        try:
            await self._drain(session, connection)
        except (TimeoutError, ConnectionError) as exc:
            # The new request has not been sent. Do not mark it as an unknown execution in Core.
            raise RuntimeError("secretary stop not confirmed") from exc
        finally:
            # wait_for_stop releases the native runtime, including on a lost acknowledgement.
            # A later turn must switch back to the persisted session before sending.
            self.loaded.discard(sid)
        if sid in self.running or not expired(row):
            raise PermissionError("secretary changed during cleanup")
        with self.store.transaction() as db:
            changed = db.execute("""UPDATE turns SET state='failed'
                WHERE sid=? AND turn=? AND message=? AND fingerprint=? AND state=?""",
                (sid, row["turn"], row["message"], row["fingerprint"], row["state"]))
            if changed.rowcount != 1:
                raise PermissionError("stale secretary cleanup")
        log.info("OPA expired secretary wait retired after host stop")
        return True

    async def close_secretary(self, session, reason):
        key = self._check_ref(session)
        with self.store.transaction() as db:
            db.execute("UPDATE sessions SET state='closed' WHERE key=? AND sid=?", (key, session.session))
        self.loaded.discard(session.session)
        # Service has already closed the relation and withdrawn its interactions.
        # Do not re-enter its dispatcher from its own close callback.
        self.hook.actions.approvals.confirmed.pop(session.session, None)
        self.hook.actions.replies.close(session.session)
        task = self.running.get(session.session)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.running.pop(session.session, None)
            with self.store.transaction() as db:
                db.execute("UPDATE turns SET state='unknown' WHERE sid=? AND state='running'", (session.session,))
        await self._drain(session, self.active_connection())

    async def _drain(self, session, connection):
        # The native drain waits for producers and adapters to stop and retains history.
        # Without a positive acknowledgement the caller must keep the session blocked.
        if (not connection or (connection.principal.org, connection.principal.agent) !=
                (session.org, session.agent)):
            raise PermissionError("no connection for secretary cleanup")
        result = await self._rpc(connection, "chat.interrupt", session.session,
                                 intent="cancel", wait_for_stop=True)
        if result.get("success") is not True:
            raise RuntimeError("host cleanup not confirmed")
