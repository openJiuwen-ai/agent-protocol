"""Gateway-facing service. Host and transport are injected capabilities."""
import asyncio
from copy import deepcopy
from dataclasses import dataclass, replace
import logging
import math
import time

from .resources import BudgetExceeded, Resources
from .ports import Center, ConversationClosed, Host, NotDelivered, Targets, Transport, permitted
from .ledger import Ledger, TERMINAL, turn_key
from .protocol import Protocol, TOOLS, epoch, parts, timestamp, uid, validate

log = logging.getLogger(__name__)
_CLOSED = object()
_ANSWERED = object()


@dataclass(frozen=True)
class Context:
    source: str
    agent: str = ""
    connection: str = ""
    session: str = ""
    role: str = ""
    call: str = ""
    task: str = ""
    request_id: str = ""
    targets: Targets = ()
    claim: str = ""
    checkpoint: dict | None = None
    profile_id: str = ""


class ToolDenied(PermissionError):
    """A public tool failure reason safe to return through OPAHook."""


class TaskRejected(Exception):
    """Host rejected a request before execution."""


class OPAService:
    def __new__(cls, *args, **kwargs):
        # Installed Gateway patches and standalone hosts still pass (directory, router),
        # including (None, None) when only local task state or credentials are needed.
        if len(args) == 2 or ("router" in kwargs and (args or "directory" in kwargs)):
            from ..legacy import LegacyOPAService
            return LegacyOPAService(*args, **kwargs)
        return super().__new__(cls)

    def __init__(self, *, center: Center, host: Host, transport: Transport,
                 state_store, keys, clock=time.time, profiles=None, signed_probes=False,
                 wait_seconds=90, heartbeat_seconds=30, task_seconds=3600, owner_seconds=900, page_size=100,
                 limits=None, retention_seconds=30 * 86400):
        if any(not math.isfinite(t) or t <= 0
               for t in (wait_seconds, heartbeat_seconds, task_seconds, owner_seconds, retention_seconds)):
            raise ValueError("positive timeouts required")
        if type(page_size) is not int or not 1 <= page_size <= 100:
            raise ValueError("invalid page size")
        self.page_size = page_size
        self.center, self.host, self.transport = center, host, transport
        self.profiles = profiles if profiles is not None else {}
        # Only explicit, mutually configured compatibility peers use the older
        # extended signed receipt and probe fields. Never infer mode from traffic.
        self.signed_probes = signed_probes
        self.db = Ledger(state_store, codec=getattr(center, "codec", None))
        self.wire = Protocol(keys, center, clock)
        self.clock, self.wait, self.interval = clock, wait_seconds, heartbeat_seconds
        self.bindings = {}
        self.generations = {}
        self.workers = {}
        self.task_seconds, self.owner_seconds = task_seconds, owner_seconds
        self.active = {}
        self.deliveries = set()
        self.deadlines_changed = asyncio.Event()
        self.waiters = {}
        self.resources = Resources(self.db, clock, limits, self.deadlines_changed)
        self.retention = retention_seconds
        self.next_cleanup = 0
        self.polling = set()
        self.running = False
        self.lifecycle = asyncio.Lock()

    def _profile(self, agent, profile_id):
        policy = self.profiles.get(agent, {}).get(profile_id)
        if not isinstance(policy, dict) or policy.get("enabled") is not True:
            raise PermissionError("secretary profile unavailable")
        version = policy.get("version")
        generation = policy.get("generation")
        if not isinstance(version, str) or not version or type(generation) is not int or generation < 0:
            raise PermissionError("invalid profile policy")
        return version, generation

    async def start(self):
        async with self.lifecycle:
            if self.running:
                return
            self.db.open()
            try:
                self.db.recover(self.clock(), self.owner_seconds)
                self.resources.recover()
                if hasattr(self.center, "start"):
                    await self.center.start()
                if hasattr(self.transport, "on_ready"):
                    self.transport.on_ready = self._relay_ready
                if hasattr(self.transport, "task_cards"):
                    self.transport.task_cards = self._task_cards
                await self.transport.start(self._receive, self._page)
                self.running = True
                self.timer = asyncio.create_task(self._maintain())
                self.expiry = asyncio.create_task(self._deadlines())
            except BaseException:
                if hasattr(self.center, "stop"):
                    await self.center.stop()
                self.db.close()
                raise

    async def stop(self):
        async with self.lifecycle:
            if not self.running:
                return
            self.running = False
            self.bindings.clear()
            self.active.clear()
            for future in self.waiters.values():
                future.cancel()
            jobs = [self.timer, self.expiry, *self.workers.values(), *self.deliveries]
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            self.workers.clear()
            try:
                await self.transport.stop()
            finally:
                self.db.close()
                if hasattr(self.center, "stop"):
                    await self.center.stop()

    def _bound(self, ctx):
        if not self.running or not ctx.connection or self.bindings.get(ctx.agent) != ctx.connection:
            raise PermissionError("stale E2A binding")

    def _round(self, ctx):
        self._bound(ctx)
        task = self.db.get("in", ctx.task)
        if not task or task["request"]["id"] != ctx.request_id:
            raise PermissionError("inactive turn")
        if task["state"] in TERMINAL:
            relation = self.db.get("inbox", task["cid"])
            if (relation["agent"], relation["session"], relation.get("profile_id")) == (
                    ctx.agent, ctx.session, ctx.profile_id):
                raise ToolDenied("task_closed")
        if task["state"] != "working":
            raise PermissionError("inactive turn")
        turn = self.db.get("turn", turn_key(task))
        if (not turn or turn["status"] != "running" or turn["claim"] != ctx.claim
                or turn["generation"] != self.generations[ctx.agent]):
            raise PermissionError("stale execution claim")
        relation = self.db.get("inbox", task["cid"])
        if (self._profile(ctx.agent, relation.get("profile_id")) != (relation["version"], relation["generation"])
                or relation["profile_id"] != ctx.profile_id
                or relation["agent"] != ctx.agent or relation["session"] != ctx.session
                or relation["closed"] or relation["expires"] <= self.clock()
                or epoch(task["request"]["task_deadline"]) <= self.clock()):
            raise PermissionError("invalid secretary session")
        return task

    def record_usage(self, ctx, operation, tokens):
        """Trusted host callback. One final usage report per inference request."""
        self._bound(ctx)
        active = self.resources.running.get(ctx.claim)
        if not active or (active[0].agent, active[0].task, active[0].request_id) != (ctx.agent, ctx.task, ctx.request_id):
            raise PermissionError("stale usage report")
        self.resources.report(ctx, operation, tokens)

    async def dispatch(self, request, context):
        if not isinstance(context, Context):
            raise PermissionError("trusted context required")
        if context.role != "secretary":
            return await self._dispatch(request, context)
        with self.resources.pause(context):
            task = self.db.get("in", context.task) if self.running else None
            if task and task["state"] == "working" and context.claim in self.resources.running:
                self._round(context)
                self.resources.require_report(context)
                if self.resources.remaining(task) <= 0:
                    raise BudgetExceeded("execution budget")
            return await self._dispatch(request, context)

    async def _dispatch(self, request, context):
        if not self.running:
            raise RuntimeError("service stopped")
        ctx = context
        request = deepcopy(request)
        kind = request["type"]
        if kind == "login" and ctx.source == "login" and ctx.connection:
            identity = await self.center.login(request["credentials"], ctx.connection)
            agent = identity["agent_id"]
            if agent not in self.wire.keys:
                raise PermissionError("unconfigured signing identity")
            if agent in self.bindings and hasattr(self.center, "attach"):
                self.center.attach(agent, self.bindings[agent])
                await self._tick(agent)
            return identity
        if ctx.agent not in self.wire.keys:
            raise PermissionError("unknown agent")
        if kind in ("ready", "disconnect") and ctx.source == "gateway" and ctx.connection:
            if kind == "disconnect":
                if self.bindings.get(ctx.agent) == ctx.connection:
                    self._detach(ctx.agent)
                return
            if self.bindings.get(ctx.agent) != ctx.connection:
                self._detach(ctx.agent)
                if hasattr(self.center, "attach"):
                    self.center.attach(ctx.agent, ctx.connection)
                self.bindings[ctx.agent] = ctx.connection
                self.generations[ctx.agent] = uid("binding")
            await self._tick(ctx.agent)
            return
        if kind == "session_end" and ctx.source == "gateway" and ctx.role == "owner" and ctx.session:
            self._bound(ctx)
            return await self._end_session(ctx)
        if ctx.source == "web" and ctx.connection and ctx.role == "owner":
            if kind == "receptions":
                if request.get("arguments", {}) != {}:
                    raise ValueError("unexpected reception query")
                await self._expire(ctx.agent)
                return {"items": [dict(conversation_id=r["cid"], sender=r["sender"],
                                       profile_id=r["profile_id"], expires=r["expires"])
                                  for r in self.db.rows("inbox")
                                  if r["agent"] == ctx.agent and not r["closed"]]}
            if kind == "close_local":
                rel = self.db.get("inbox", request["conversation_id"])
                if not rel or rel["agent"] != ctx.agent:
                    raise PermissionError("unknown conversation")
                if not rel.get("released"):
                    await self._release(rel)
                return {"closed": True}
            if kind == "snapshot":
                await self._expire(ctx.agent)
                return [{k: v for k, v in item.items() if k != "checkpoint"}
                        for item in self.db.rows("pending")
                        if item["agent"] == ctx.agent and item["state"] == "pending"
                        and item["expires"] > self.clock()]
            if kind == "grants":
                return {"items": [dict(interaction_id=i["interaction_id"], content=i["content"], profile_id=i["profile_id"],
                                       expires=self.db.get("inbox", i["cid"])["expires"])
                                  for i in self.db.rows("pending")
                                  if i["agent"] == ctx.agent and self.active_grant(i)]}
            if kind == "revoke":
                args = request["arguments"]
                if set(args) != {"interaction_id"}:
                    raise ValueError("interaction_id required")
                with self.db.transaction():
                    item = self.db.get("pending", args["interaction_id"])
                    if not item or item["agent"] != ctx.agent or item.get("scope") != "session":
                        raise PermissionError("unknown authorization")
                    self.db.put("pending", item["interaction_id"], dict(item, revoked=True))
                return {"ok": True}
            if kind == "delivery_status":
                args = request["arguments"]
                if set(args) != {"interaction_id"}:
                    raise ValueError("interaction_id required")
                item = self.db.get("pending", args["interaction_id"])
                if not item or item["agent"] != ctx.agent:
                    raise PermissionError("unknown interaction")
                return dict(interaction_id=item["interaction_id"], state=item["state"],
                            delivery=item.get("delivery", "unknown" if item["state"] == "decided" else None))
            if kind == "decision":
                return await self._decide(ctx, request["arguments"])
        if ctx.source != "e2a" or not ctx.session or not ctx.call or ctx.role not in ("owner", "secretary"):
            raise PermissionError("invalid tool source")
        self._bound(ctx)
        if ctx.role == "owner" and (ctx.task or ctx.request_id):
            raise PermissionError("unexpected owner turn")
        if ctx.role == "secretary" and kind == "tool" and request.get("tool") == "opa_reply":
            saved = self.db.get("reply_call", [ctx.agent, ctx.session, ctx.task, ctx.request_id, ctx.call])
            if saved:
                if saved["args"] != request["arguments"]:
                    raise ValueError("reply conflict")
                return dict(receipt="duplicate", task_state=saved["state"])
        parent = self._round(ctx) if ctx.role == "secretary" else None
        if kind == "approval" and parent:
            return await self._notify(ctx, parent, dict(
                type="native", content=request["content"], native=deepcopy(request.get("native"))))
        if kind != "tool":
            raise PermissionError("invalid event")
        tool, args = request["tool"], request["arguments"]
        if tool in ("opa_find", "opa_send") and hasattr(self.center, "requires_login"):
            if self.center.requires_login(ctx.agent):
                raise ToolDenied("opa_login_required")
            if not self.transport.ready or not self.center.is_active(ctx.agent, ctx.connection):
                raise ToolDenied("opa_reconnecting")
        if tool == "opa_find":
            validate("FindToolParams", args)
            if parent and (not self._forwardable(parent) or not ctx.targets):
                return {"cards": []}
            page = await self.center.find(ctx.agent, args, ctx.targets if parent else None)
            self._bound(ctx)
            if isinstance(page, list):  # Pre-pagination injected Center adapters.
                page = {"cards": page}
            if parent:
                self._round(ctx)
                return dict(page, cards=[c for c in page["cards"]
                                         if permitted(ctx.targets, c["agent_id"], c["profile_id"])])
            return page
        if tool not in TOOLS:
            raise PermissionError("unknown tool")
        validate(TOOLS[tool], args)
        if tool == "opa_task":
            return await self._query(ctx, args)
        if tool in ("opa_send", "opa_close"):
            if parent and (not self._forwardable(parent) or "allow_forward" in args):
                if tool == "opa_send":
                    return failed_send("not_permitted")
                raise PermissionError("forwarding prohibited")
            if args.get("ext"):
                raise ValueError("unsupported extension")
            if parent and "task" not in args and tool == "opa_send":
                args["allow_forward"] = False
            return await self._outbound(ctx, tool, args)
        if not parent:
            raise PermissionError("secretary only")
        if tool == "opa_reply":
            return await self._reply(ctx, parent, args)
        return await self._notify(ctx, parent, args)

    @staticmethod
    def _forwardable(task):
        msg = task["request"]
        return msg["origin"] == "owner" and msg.get("label", {}).get("forward") == "domain"

    async def _end_session(self, ctx):
        # A host-confirmed deletion is distinct from a disconnect or chat.final.
        with self.db.transaction():
            self.db.put("ended", [ctx.agent, ctx.session], {"at": self.clock()})
        targets = {}
        for task in self.db.rows("out"):
            if (task["agent"], task["session"], task["role"]) != (ctx.agent, ctx.session, "owner"):
                continue
            mapping = [ctx.agent, ctx.session, task["target"], task["profile_id"]]
            rel = self.db.get("active", mapping)
            if rel and rel["id"] == task["cid"] and rel["expires"] > self.clock():
                targets[rel["id"]] = dict(to=task["target"], profile_id=task["profile_id"])
        results = await asyncio.gather(*(
            self._outbound(replace(ctx, call="session_end:" + cid), "opa_close", args)
            for cid, args in targets.items()), return_exceptions=True)
        return {"closed": all(r == {"closed": True} for r in results)}

    def _detach(self, agent):
        connection = self.bindings.pop(agent, None)
        if connection and hasattr(self.center, "detach"):
            self.center.detach(agent, connection)
        for (target, _), job in list(self.workers.items()):
            if target == agent:
                job.cancel()
        for (sender, _), future in self.waiters.items():
            if sender == agent:
                future.cancel()

    async def _relay_ready(self):
        async def renew(agent):
            try:
                await self._tick(agent)
            except Exception:
                log.exception("OPA maintenance failed")

        if self.running:
            await asyncio.gather(*(renew(agent) for agent in list(self.bindings)))

    async def _maintain(self):
        while True:
            await asyncio.sleep(self.interval)
            await self._relay_ready()

    async def _tick(self, agent):
        connection = self.bindings.get(agent)
        if not connection:
            return
        await self._expire(agent)
        if self.clock() >= self.next_cleanup:
            self.db.cleanup(self.clock(), self.retention)
            self.next_cleanup = self.clock() + min(3600, self.retention)
        self.deadlines_changed.set()
        for rel in self.db.rows("inbox"):
            if rel["agent"] != agent:
                continue
            if rel["closed"] or rel["expires"] <= self.clock():
                if not rel.get("released"):
                    await self._release(rel)
            else:
                self._schedule(rel)
        self._poll_children(agent)
        if self.transport.ready and self.bindings.get(agent) == connection:
            await self.center.heartbeat(agent, connection)

    def _poll_children(self, agent):
        for child in self.db.rows("out"):
            if (not child["parent"] or child["agent"] != agent or child["state"] in TERMINAL
                    or child["task"] in self.polling or self.db.get("closed", child["cid"])):
                continue
            parent = self.db.get("in", child["parent"])
            if not parent or parent["state"] != "working":
                continue
            rel = self.db.get("inbox", parent["cid"])
            turn = self.db.get("turn", turn_key(parent))
            if rel["closed"] or not turn.get("parked"):
                continue
            ctx = Context("e2a", agent, self.bindings[agent], rel["session"], "secretary",
                          profile_id=rel["profile_id"], task=parent["task"], request_id=parent["request"]["id"], claim=turn["claim"])
            self.polling.add(child["task"])
            job = asyncio.create_task(self._poll_child(ctx, child["task"]))
            self.deliveries.add(job)
            job.add_done_callback(self.deliveries.discard)

    async def _poll_child(self, ctx, task):
        try:
            async with asyncio.timeout(self.wait):
                await self._query(ctx, {"task": task})
        except Exception:
            log.debug("child sync deferred", exc_info=True)
        finally:
            self.polling.discard(task)

    def _schedule_child(self, event):
        row = self.db.get("child", event["id"])
        if row and row["state"] == "queued":
            self._schedule(self.db.get("inbox", row["cid"]))

    async def _release(self, rel):
        with self.db.transaction():
            rel["closed"] = True
            self.db.put("inbox", rel["cid"], rel)
            self.db.stop_turns(rel["cid"])
            waiting = self._record_close(rel["sender"], rel["cid"]) if rel["sender"] in self.wire.keys else []
        for request_id in waiting:
            self._wake(rel["sender"], request_id, _CLOSED)
        for item in self.db.rows("pending"):
            if item["cid"] == rel["cid"]:
                future = self.waiters.get((rel["agent"], item["interaction_id"]))
                if future:
                    future.cancel()
        job = self.workers.get((rel["agent"], rel["cid"]))
        if job and job != asyncio.current_task():
            job.cancel()
        try:
            await self.host.close(rel["agent"], rel["session"])
        except Exception:
            log.exception("secretary cleanup pending")
        else:
            with self.db.transaction():
                self.db.put("inbox", rel["cid"], dict(rel, released=True))

    def _schedule(self, rel):
        key = rel["agent"], rel["cid"]
        if key in self.workers and self.workers[key].done():
            self.workers.pop(key)
        if key not in self.workers and key[0] in self.bindings:
            self.workers[key] = asyncio.create_task(self._run(key))

    async def _deadlines(self):
        """Deadline processing is independent of both host execution and lease heartbeats."""
        while self.running:
            self.deadlines_changed.clear()
            try:
                for agent in list(self.bindings):
                    await self._expire(agent)
                limits = [rel["expires"] for rel in self.db.rows("inbox")
                          if rel["agent"] in self.bindings and not rel["closed"]]
                for task in self.db.rows("in"):
                    rel = self.db.get("inbox", task["cid"])
                    if (task["state"] not in TERMINAL and not rel["closed"]
                            and rel["agent"] in self.bindings):
                        limits.append(epoch(task["request"]["task_deadline"]))
                for ctx, _, paused in self.resources.running.values():
                    task = self.db.get("in", ctx.task)
                    if not paused and task["state"] == "working":
                        remaining = self.resources.remaining(task)
                        limits.append(self.clock() + min(remaining, 30))
                limits.extend(i["expires"] for i in self.db.rows("pending")
                              if i["agent"] in self.bindings and i["state"] == "pending")
                if not limits:
                    await self.deadlines_changed.wait()
                else:
                    async with asyncio.timeout(max(0.01, min(limits) - self.clock())):
                        await self.deadlines_changed.wait()
            except TimeoutError:
                continue
            except Exception:
                log.exception("OPA deadline processing failed")
                await asyncio.sleep(1)

    async def _expire(self, agent):
        if self.resources.running:
            self.resources.flush(self.clock())
        for rel in self.db.rows("inbox"):
            if rel["agent"] != agent or rel["closed"]:
                continue
            try:
                policy = self._profile(agent, rel.get("profile_id"))
            except PermissionError:
                policy = None
            # This host cannot strip already loaded context after revocation.
            if rel["expires"] <= self.clock() or policy != (rel.get("version"), rel.get("generation")):
                await self._release(rel)
        for item in self.db.rows("pending"):
            if (item["agent"] == agent and item["type"] == "notice" and item["state"] == "pending"
                    and item["expires"] <= self.clock()):
                with self.db.transaction():
                    self.db.put("pending", item["interaction_id"], dict(item, state="expired"))
        for snapshot in self.db.rows("in"):
            task = self.db.get("in", snapshot["task"])
            if task["state"] in TERMINAL or task["request"]["to"] != agent:
                continue
            rel = self.db.get("inbox", task["cid"])
            if rel["closed"] or rel["expires"] <= self.clock():
                continue
            exhausted = task["state"] == "working" and self.resources.remaining(task) <= 0
            if not exhausted and not self.db.due(task, self.clock()):
                continue
            key = agent, task["cid"]
            if self.active.get(key) == turn_key(task):
                self.workers[key].cancel()
            if exhausted:
                await self._fail(task, "unable", self.db.get("turn", turn_key(task))["claim"], budget=True)
            else:
                await self._fail(task, "timeout")
            self._schedule(rel)

    async def _run(self, key):
        agent, cid = key
        generation = self.generations[agent]
        try:
            while self.running and agent in self.bindings and self.generations[agent] == generation:
                rel = self.db.get("inbox", cid)
                if rel["closed"] or rel["expires"] <= self.clock():
                    return
                candidate = self._next_turn(cid, generation)
                if not candidate:
                    return
                task, previous = candidate
                msg = task["request"]
                ctx = Context("e2a", agent, self.bindings[agent], rel["session"],
                              "secretary", task=task["task"], request_id=msg["id"])
                try:
                    version, generation_id = self._profile(agent, rel.get("profile_id"))
                    if (version, generation_id) != (rel.get("version"), rel.get("generation")):
                        raise PermissionError("profile policy changed")
                except PermissionError:
                    log.warning("OPA secretary profile unavailable, execution suspended")
                    return
                ctx = replace(ctx, profile_id=rel["profile_id"])
                run = self.host.run
                unavailable = False
                child = None
                if previous.get("parked"):
                    child = self._pending_child(task)
                    if not child:
                        return
                elif previous["status"] != "queued":
                    # Only the host can distinguish a crash before launch from an unknown effect.
                    inspect = getattr(self.host, "recover", None)
                    if not inspect:
                        return
                    try:
                        action = await inspect(ctx, deepcopy(msg), deepcopy(previous))
                    except Exception:
                        log.exception("OPA recovery evidence unavailable")
                        return
                    if action == "unavailable" and previous.get("interaction"):
                        unavailable = True
                    elif action == "resume":
                        run = getattr(self.host, "resume", None)
                        if not run:
                            return
                    elif action != "not_started" or previous.get("interaction"):
                        return
                    self._bound(ctx)
                    if self.generations[agent] != generation:
                        return
                with self.db.transaction():
                    turn = self.db.claim(task, previous, self.clock(), generation)
                    if not turn:
                        continue
                    turn.pop("parked", None)
                    if child:
                        if not self.db.child_state(child["event"], "queued", "dispatching"):
                            raise RuntimeError("child delivery already claimed")
                        turn.pop("interaction", None)
                        turn["child_event"] = child["event"]["id"]
                    self.db.put("turn", turn_key(task), turn)
                ctx = replace(ctx, claim=turn["claim"])
                self.active[key] = turn_key(task)
                self.resources.start(ctx)
                try:
                    if self.resources.remaining(task) <= 0:
                        await self._fail(task, "unable", ctx.claim, budget=True)
                    elif unavailable:
                        await self._fail(task, "unable", ctx.claim)
                    else:
                        self.resources.expect(ctx)
                        if child:
                            await self.host.followup(ctx, deepcopy(child["event"]))
                        else:
                            await run(ctx, deepcopy(msg))
                        self.resources.require_report(ctx)
                    with self.db.transaction():
                        if child:
                            self.db.child_state(child["event"], "dispatching", "delivered")
                        current = self.db.get("turn", turn_key(task))
                        if (current["claim"] == ctx.claim and current["status"] == "running"
                                and any(t["parent"] == ctx.task for t in self.db.rows("out"))):
                            self.db.put("turn", turn_key(task), dict(current, parked=True))
                except (ConnectionError, TimeoutError):
                    # The host might already have performed an external operation.
                    with self.db.transaction():
                        current = self.db.get("turn", turn_key(task))
                        if current["claim"] == turn["claim"] and current["status"] == "running":
                            self.db.put("turn", turn_key(task), dict(current, status="unknown"))
                            if current.get("interaction"):
                                self.db.delivery(current["interaction"], "dispatching", "unknown")
                    return
                except Exception as exc:
                    log.warning("OPA secretary task %s failed (%s)", task["task"], type(exc).__name__)
                    if (self.db.get("in", task["task"]) == task
                            and not self.db.get("inbox", cid)["closed"]
                            and epoch(msg["task_deadline"]) > self.clock()):
                        reason = "declined" if isinstance(exc, TaskRejected) else "unable"
                        await self._fail(task, reason, ctx.claim, budget=isinstance(exc, BudgetExceeded))
                finally:
                    self.resources.stop(ctx)
                    if child:
                        with self.db.transaction():
                            self.db.child_state(child["event"], "dispatching", "unknown")
                    self.active.pop(key, None)
                # chat.final alone leaves the task working. Do not run it again on heartbeat.
        finally:
            self.workers.pop(key, None)
            if self.running and agent in self.bindings and (
                    self.generations[agent] != generation or asyncio.current_task().cancelling()):
                rel = self.db.get("inbox", cid)
                if not rel["closed"]:
                    self._schedule(rel)

    def _pending_child(self, task):
        if not callable(getattr(self.host, "followup", None)):
            return None
        return next((c for c in self.db.rows("child") if c["parent"] == task["task"]
                     and c["request_id"] == task["request"]["id"] and c["state"] == "queued"), None)

    def _next_turn(self, cid, generation):
        queued = None
        for turn in self.db.rows("turn"):
            if turn["cid"] != cid or turn["status"] in ("finished", "stopped"):
                continue
            task = self.db.get("in", turn["task"])
            if task["state"] == "waiting":
                return None
            if epoch(task["request"]["task_deadline"]) <= self.clock():
                self.deadlines_changed.set()
                return None
            if turn.get("parked"):
                if self._pending_child(task):
                    return task, turn
                if turn.get("generation") != generation:
                    with self.db.transaction():
                        self.db.put("turn", turn_key(task), dict(turn, generation=generation))
                continue
            if turn["status"] == "queued":
                queued = queued or (task, turn)
            elif turn["status"] == "unknown" or turn.get("generation") != generation:
                return task, turn
        return queued

    def _task_cards(self, local, params, serving, close=False):
        if close:
            if serving:
                rel = self.db.get("inbox", params["conversation_id"])
                if not rel:
                    return None
                source, profile = rel.get("source_profile"), rel["profile_id"]
            else:
                task = next((t for t in self.db.rows("out") if t["cid"] == params["conversation_id"]
                             and t["agent"] == local), None)
                if not task:
                    raise PermissionError("unknown conversation")
                source, profile = task["requests"][0]["from"].get("profile_id"), task["profile_id"]
        else:
            task = self.db.get("in" if serving else "out", params["task"] if serving else [local, params["task"]])
            if not task:
                raise PermissionError("unknown task")
            request = task["request"] if serving else task["requests"][0]
            source, profile = request["from"].get("profile_id"), request["profile_id"]
        name = self.center.codec.name
        return name(source) if source else None, name(profile)

    async def _route(self, agent, target, cid, refresh=False):
        """Only for an already authorized relationship, never for discovering a card."""
        resolve = getattr(self.center, "resolve_route", None)
        route = (await resolve(agent, target, cid) if resolve else
                 await self.center.resolve(agent, target, refresh))
        if route["agent_id"] != target:
            raise PermissionError("route target changed")
        return route

    def _check_sender(self, ctx, msg):
        if ctx is None:  # Publishing a previously committed reply or terminal event.
            return
        self._bound(ctx)
        if ctx.role == "secretary":
            self._round(ctx)
        if msg["kind"] == "request":
            if self.db.get("closed", msg["conversation_id"]):
                return _CLOSED
            if ctx.role == "owner" and self.db.get("ended", [ctx.agent, ctx.session]):
                raise NotDelivered("owner session ended")

    async def _deliver(self, msg, card=None, ctx=None):
        agent, target = msg["from"]["agent"], msg["to"]
        if target in self.bindings:
            if self._check_sender(ctx, msg) is _CLOSED:
                return _CLOSED
            return await self._receive(msg)
        new_task = msg["kind"] == "request" and msg["seq"] == 1
        for refresh in (False, True):
            if refresh or card is None:
                if new_task:
                    card = await self.center.resolve(agent, target, refresh, msg["profile_id"])
                    if card["agent_id"] != target or card.get("profile_id") != msg["profile_id"]:
                        raise PermissionError("route target changed")
                else:
                    try:
                        card = await self._route(agent, target, msg["conversation_id"], refresh)
                    except (PermissionError, RuntimeError, ConnectionError, TimeoutError) as exc:
                        raise NotDelivered("no route for existing conversation") from exc
            if self._check_sender(ctx, msg) is _CLOSED:
                return _CLOSED
            try:
                return await self.transport.send(card, deepcopy(msg))
            except NotDelivered:
                if refresh:
                    raise

    async def _authorize(self, ctx, target, content, profile_id=None):
        task = self._round(ctx)
        policy = self.host.authorize(ctx, target, deepcopy(content))
        if policy == "confirm":
            if content is None:
                raise PermissionError("invalid confirmation scope")
            outbound = dict(to=target, parts=parts(content))
            if profile_id:
                outbound["profile_id"] = profile_id
            previous = self.db.approval(task)
            if not previous or previous["outbound"] != outbound or previous.get("consumed_by"):
                answer = await self._notify(ctx, task, dict(
                    type="confirm", content="请确认是否向指定收件人发送以下内容", outbound=outbound))
                if not answer["approved"]:
                    raise PermissionError("disclosure declined")
                self._round(ctx)
                policy = self.host.authorize(ctx, target, deepcopy(content))
        if policy is not None and policy is not True and policy != "confirm":
            raise PermissionError("outbound denied")
        return policy == "confirm"

    async def _deliver_until_closed(self, ctx, msg, card, future):
        """A close can be acknowledged while the original receipt is still in transit."""
        if msg["kind"] == "close":
            return await self._deliver(msg, card, ctx)
        delivery = asyncio.create_task(self._deliver(msg, card, ctx))
        try:
            await asyncio.wait((delivery, future), return_when=asyncio.FIRST_COMPLETED)
            if future.done():
                # A verified event proves acceptance even if the receipt never arrives.
                return _CLOSED if future.result() is _CLOSED else _ANSWERED
            return await delivery
        finally:
            if not delivery.done():
                delivery.cancel()
            await asyncio.gather(delivery, return_exceptions=True)

    def _saved_send_result(self, agent, msg):
        task = self.db.get("out", [agent, msg["task"]])
        event = next((e for e in task["events"] if e["reply_to"] == msg["id"]), None)
        if event and task["parent"]:
            self.db.child_state(event, "queued", "inline")
        if not event:
            if self.db.get("closed", msg["conversation_id"]):
                return send_result(msg, _CLOSED)
            if task["state"] == "submitted":
                raise OutcomeUnknown(msg)
        return send_result(msg, event)

    def _call_result(self, call):
        result = call["result"]
        if result.get("status") == "pending" and self.db.get("closed", call["message"]["conversation_id"]):
            return failed_send("conversation_closed")
        return result

    async def _outbound(self, ctx, tool, args):
        target = args["to"]
        if "task" in args:
            original_task = self.db.get("out", [ctx.agent, args["task"]])
            if (not original_task or not original_task.get("profile_id")
                    or original_task["target"] != target or original_task["session"] != ctx.session
                    or original_task["role"] != ctx.role or original_task["parent"] != ctx.task
                    or args.get("profile_id", original_task["profile_id"]) != original_task["profile_id"]):
                raise PermissionError("task profile mismatch")
            args = dict(args, profile_id=original_task["profile_id"])
        profile = args["profile_id"]
        if ctx.role == "secretary" and (not ctx.targets or not permitted(ctx.targets, target, profile)):
            if tool == "opa_send":
                return failed_send("not_permitted")
            raise PermissionError("forwarding target prohibited")
        mapping = [ctx.agent, ctx.session, target, profile]
        call = [ctx.agent, ctx.session, ctx.call]
        prior = self.db.get("call", call)
        if prior:
            if prior["args"] != args or prior["tool"] != tool or prior["parent"] != ctx.task:
                raise ValueError("call conflict")
            if "result" in prior:
                return self._call_result(prior)
            original = prior["message"]
            if tool == "opa_send" and not prior.get("undelivered"):
                saved = self.db.get("out", [ctx.agent, original["task"]])
                if (ctx.agent, original["id"]) in self.waiters:
                    raise ValueError("call already waiting")
                if (saved["state"] == "submitted" and saved["requests"][-1]["id"] == original["id"]
                        and not self.db.get("closed", original["conversation_id"])):
                    await self._query(ctx, {"task": original["task"]})
                with self.db.transaction():
                    return self._saved_send_result(ctx.agent, original)
        card = None
        if (tool == "opa_send" and "task" not in args) or hasattr(self.center, "live_row"):
            # Verify the original card before reserving a continuation in the ledger.
            card = await self.center.resolve(ctx.agent, target, False, profile)
            if card["agent_id"] != target or card.get("profile_id") != profile:
                raise PermissionError("target mismatch")
            if hasattr(self.center, "live_row"):
                source = self.center.codec.name(ctx.profile_id) if ctx.role == "secretary" else None
                await self.center.live_row(ctx.agent, self.center.identity(ctx.agent)[1],
                                           source, own=True, public=source is None)
        self._bound(ctx)
        confirmation = False
        if ctx.role == "secretary":
            self._round(ctx)
            if not self.db.get("call", call):
                confirmation = await self._authorize(ctx, target, args.get("parts"), profile)
        with self.db.transaction():
            existing = self.db.get("call", call)
            if existing:
                if existing["args"] != args or existing["tool"] != tool or existing["parent"] != ctx.task:
                    raise ValueError("call conflict")
                if "result" in existing:
                    return self._call_result(existing)
                msg = existing["message"]
                if tool == "opa_send" and not existing.get("undelivered"):
                    return self._saved_send_result(ctx.agent, msg)
                if ctx.role == "secretary":
                    # Recheck current policy without opening a second interaction on a retry.
                    policy = self.host.authorize(ctx, target, deepcopy(args.get("parts")))
                    if policy == "confirm" and "approval" not in msg:
                        raise PermissionError("retry requires new authorization")
                    if policy is not None and policy is not True and policy != "confirm":
                        raise PermissionError("outbound denied")
                existing.pop("undelivered", None)
                self.db.put("call", call, existing)
            else:
                if tool == "opa_send" and ctx.role == "owner" and self.db.get("ended", [ctx.agent, ctx.session]):
                    raise PermissionError("owner session ended")
                if tool == "opa_close":
                    rel = self.db.get("active", mapping)
                    if not rel:
                        # Remember the no-op so a late retry cannot close a future relationship.
                        result = {"closed": True}
                        self.db.put("call", call, dict(tool=tool, args=args, parent=ctx.task,
                                                       result=result, at=self.clock()))
                        return result
                    msg = rel.get("closing") or self.wire.message(ctx.agent, target, rel["id"], "close", 1, profile_id=profile)
                    self.db.put("active", mapping, dict(rel, closing=msg))
                else:
                    if ctx.role == "secretary" and "task" not in args:
                        used = sum(t["parent"] == ctx.task for t in self.db.rows("out"))
                        if used >= self.resources.limits.get("fanout", math.inf):
                            raise BudgetExceeded("fanout")
                    msg = self.db.reserve(ctx, args, self.wire, self.task_seconds,
                                          confirmation=confirmation)
                existing = dict(tool=tool, args=args, message=msg, parent=ctx.task)
                self.db.put("call", call, existing)
        key = ctx.agent, msg["id"]
        if key in self.waiters:
            raise ValueError("call already waiting")
        future = self.waiters[key] = asyncio.get_running_loop().create_future()
        deadline = asyncio.get_running_loop().time() + self.wait
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    receipt = await self._deliver_until_closed(ctx, msg, card, future)
            except ConversationClosed:
                if tool != "opa_send":
                    raise
                with self.db.transaction():
                    waiting = self._record_close(ctx.agent, msg["conversation_id"])
                    self.db.rejected_closed(msg)
                    self.db.put("call", call, dict(existing, result=send_result(msg, _CLOSED)))
                for request_id in waiting:
                    self._wake(ctx.agent, request_id, _CLOSED)
                receipt = _CLOSED
            except NotDelivered:
                with self.db.transaction():
                    self.db.put("call", call, dict(existing, undelivered=True))
                raise
            except (TimeoutError, ConnectionError) as exc:
                raise OutcomeUnknown(msg) from exc
            self._bound(ctx)
            if receipt is _CLOSED or receipt is _ANSWERED:
                if ctx.role == "secretary":
                    self._round(ctx)
                with self.db.transaction():
                    result = (send_result(msg, _CLOSED) if receipt is _CLOSED
                              else self._saved_send_result(ctx.agent, msg))
                    self.db.put("call", call, dict(existing, result=result))
                return result
            if self.signed_probes and tool == "opa_send":
                await self.wire.verify(target, receipt, requester=ctx.agent)
                if receipt.get("request_digest") != self.wire.request_digest(msg):
                    raise ValueError("mismatched request digest")
                receipt = {k: v for k, v in receipt.items() if k not in {"sig", "request_digest"}}
            validate("ReceiptEvent", receipt)
            if receipt["request_message_id"] != msg["id"]:
                raise ValueError("receipt mismatch")
            if tool == "opa_close":
                await self.wire.verify(target, receipt, requester=ctx.agent)
                if receipt.get("conversation_id") != msg["conversation_id"] or receipt.get("conversation_state") != "closed":
                    raise ValueError("invalid close receipt")
                result = {"closed": True}
                with self.db.transaction():
                    waiting = self._record_close(ctx.agent, msg["conversation_id"])
                for request_id in waiting:
                    self._wake(ctx.agent, request_id, _CLOSED)
            else:
                if receipt.get("task_state") not in ("submitted", "working"):
                    raise ValueError("missing or mismatched task receipt")
                self._bound(ctx)
                with self.db.transaction():
                    task = self.db.get("out", [ctx.agent, msg["task"]])
                    if task["state"] == "submitted" and task["requests"][-1]["id"] == msg["id"]:
                        task["state"] = "working"
                        task["accepted_id"] = msg["id"]
                        task["last_activity"] = self.clock()
                        self.db.put("out", [ctx.agent, msg["task"]], task)
                event = next((m for m in task["events"] if m["reply_to"] == msg["id"]), None)
                if not event:
                    try:
                        event = await asyncio.wait_for(future, max(0, deadline - asyncio.get_running_loop().time()))
                    except TimeoutError:
                        pass
                result = send_result(msg, event)
            self._bound(ctx)
            if ctx.role == "secretary":
                self._round(ctx)
            with self.db.transaction():
                if tool == "opa_send" and ctx.role == "secretary" and event and event is not _CLOSED:
                    self.db.child_state(event, "queued", "inline")
                self.db.put("call", call, dict(existing, result=result))
            return result
        finally:
            self.waiters.pop(key, None)

    def _record_close(self, agent, cid):
        """Caller holds the write transaction. Never rewrite historical task state."""
        self.db.put("closed", cid, {"closed": True})
        waiting = []
        for task in self.db.rows("out"):
            if task["agent"] == agent and task["cid"] == cid:
                mapping = [agent, task["session"], task["target"], task["profile_id"]]
                active = self.db.get("active", mapping)
                if active and active["id"] == cid:
                    self.db.delete("active", mapping)
                waiting.append(task["requests"][-1]["id"])
        return waiting

    def _wake(self, agent, request_id, value):
        future = self.waiters.get((agent, request_id))
        if future and not future.done():
            future.set_result(value)

    async def _receive(self, message, *, source_gateway=None):
        msg = deepcopy(message)
        agent = msg["to"]
        if not self.running or agent not in self.bindings:
            raise NotDelivered("not here")
        generation = self.generations[agent]
        await self.wire.verify_message(msg, agent)
        if (msg["kind"] == "request" and msg["seq"] == 1
                and not self.db.get("received", [msg["from"]["agent"], msg["id"]])):
            # Recheck publication with a local identity, never impersonate a remote sender.
            sender = msg["from"]["agent"]
            viewer = sender if sender in self.bindings else agent
            card = await self.center.resolve(viewer, agent, False, msg["profile_id"])
            if card.get("agent_id") != agent or card.get("profile_id") != msg["profile_id"]:
                raise PermissionError("profile unavailable")
        if source_gateway and msg["kind"] in ("request", "close"):
            # A valid signature alone does not authorize a different return Gateway.
            sender = msg["from"]["agent"]
            rel = self.db.get("inbox", msg["conversation_id"])
            if rel and (rel["agent"], rel["sender"], rel.get("profile_id")) == (agent, sender, msg["profile_id"]):
                route = await self._route(agent, sender, rel["cid"])
            else:
                route = await self.center.resolve(agent, sender, False, msg["from"].get("profile_id"))
            if (route.get("agent_id") != sender or route.get("gateway_id") != source_gateway
                    or route.get("relay_url") != self.transport.relay_url):
                raise PermissionError("request source mismatch")
        if not self.running or agent not in self.bindings or generation != self.generations[agent]:
            raise NotDelivered("not here")
        if msg["kind"] not in ("request", "close"):
            with self.db.transaction():
                self.db.result(msg, self.clock())
            self._wake(agent, msg["reply_to"], msg)
            self._schedule_child(msg)
            return
        key = [msg["from"]["agent"], msg["id"]]
        with self.db.transaction():
            saved = self.db.get("received", key)
            if saved:
                if saved["msg"] != msg:
                    raise ValueError("message conflict")
                if self.signed_probes and msg["kind"] == "request" and "sig" not in saved["receipt"]:
                    saved["receipt"] = self.wire.sign(agent, dict(
                        saved["receipt"], request_digest=self.wire.request_digest(msg)))
                    self.db.put("received", key, saved)
                return saved["receipt"]
            self.resources.admit(msg, self.clock())
            policy = self._profile(agent, msg["profile_id"]) if msg["kind"] == "request" else None
            fields = self.db.accept(msg, self.clock(), policy)
            receipt = dict(type="receipt", request_message_id=msg["id"], receipt="accepted", **fields)
            if self.signed_probes and msg["kind"] == "request":
                receipt["request_digest"] = self.wire.request_digest(msg)
            if self.signed_probes or msg["kind"] == "close":
                receipt = self.wire.sign(agent, receipt)
            self.db.put("received", key, dict(msg=msg, receipt=receipt, source_gateway=source_gateway))
        self.deadlines_changed.set()
        rel = self.db.get("inbox", msg["conversation_id"])
        if rel["closed"]:
            await self._release(rel)
        else:
            self._schedule(rel)
        return receipt

    async def _reply(self, ctx, task, args):
        content = parts(args["content"])
        target = task["request"]["from"]["agent"]
        confirmation = await self._authorize(ctx, target, content, task["request"]["from"].get("profile_id"))
        task = self._round(ctx)
        fields = {}
        if args.get("type") == "ask":
            fields["phase"] = "input_required"
            if "missing" in args:
                fields["missing"] = args["missing"]
        elif "missing" in args:
            raise ValueError("missing only applies to ask")
        call = [ctx.agent, ctx.session, ctx.task, ctx.request_id, ctx.call]
        await self._commit(task, "update" if fields else "reply", content,
                           reply_call=(call, args), claim=ctx.claim, confirmation=confirmation, **fields)
        return dict(receipt="accepted", task_state=task["state"])

    async def _fail(self, task, reason, claim=None, *, budget=False):
        outcome = "rejected" if reason == "declined" else "failed"
        await self._commit(task, "event", parts("budget_exceeded" if budget else reason), claim=claim,
                           outcome=outcome, reason_code=reason, budget=budget)

    async def _commit(self, task, kind, content, *, reply_call=None, claim=None, confirmation=False, budget=False, **fields):
        req = task["request"]
        msg = self.wire.message(req["to"], req["from"]["agent"], task["cid"], kind,
                                len(task["events"]) + 1, task=task["task"],
                                profile_id=req["profile_id"], reply_to=req["id"], parts=content, **fields)
        with self.db.transaction():
            if reply_call:
                msg = self.db.disclose(task, msg, self.wire, confirmation)
            self.db.finish(task, msg, self.clock(), claim, budget=budget)
            if reply_call:
                call, args = reply_call
                self.db.put("reply_call", call, dict(args=args, state=task["state"]))
        self.deadlines_changed.set()
        if budget or msg.get("reason_code") == "timeout":
            # A slow peer cannot hold up other deadline transitions.
            delivery = asyncio.create_task(self._publish(msg))
            self.deliveries.add(delivery)
            delivery.add_done_callback(self.deliveries.discard)
        else:
            await self._publish(msg)

    async def _publish(self, msg):
        try:
            async with asyncio.timeout(self.wait):
                saved = self.db.get("received", [msg["to"], msg["reply_to"]])
                if saved and saved.get("source_gateway") and not getattr(self.transport, "direct", False):
                    route = dict(gateway_id=saved["source_gateway"], relay_url=self.transport.relay_url)
                    await self.transport.send(route, msg)
                else:
                    await self._deliver(msg)
        except (ConnectionError, TimeoutError, NotDelivered):
            log.warning("OPA reply committed, awaiting sync")
        except Exception:
            log.exception("OPA committed event delivery failed")

    async def _page(self, query, *, source_gateway=None, expected_recipient=None):
        if query.keys() - {"auth", "task", "after_peer_seq", "limit"}:
            raise ValueError("invalid sync query")
        auth = query["auth"]
        if self.signed_probes:
            if not auth.get("nonce") or not auth.get("request_message_id"):
                raise PermissionError("missing probe")
            validate("SyncAuthToken", {k: v for k, v in auth.items() if k not in {"nonce", "request_message_id"}})
        else:
            validate("SyncAuthToken", auth)
        cursor, limit = query["after_peer_seq"], query.get("limit", 100)
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid page range")
        task = self.db.get("in", query["task"])
        if (not task or auth["task"] != task["task"] or abs(self.clock() - epoch(auth["ts"])) > 60
                or task["request"]["from"]["agent"] != auth["agent"]):
            raise PermissionError("unknown task")
        agent = task["request"]["to"]
        if expected_recipient and agent != expected_recipient:
            raise PermissionError("sync recipient mismatch")
        if agent not in self.bindings:
            raise NotDelivered("not here")
        generation = self.generations[agent]
        await self.wire.verify(auth["agent"], auth, requester=agent)
        if source_gateway:
            peer = await self._route(agent, auth["agent"], task["cid"])
            if (peer.get("agent_id") != auth["agent"] or peer.get("gateway_id") != source_gateway
                    or peer.get("relay_url") != self.transport.relay_url):
                raise PermissionError("sync source mismatch")
        await self._expire(agent)
        if agent not in self.bindings or generation != self.generations[agent]:
            raise PermissionError("stale binding")
        task = self.db.get("in", query["task"])
        rel = self.db.get("inbox", task["cid"])
        if cursor > len(task["events"]):
            raise ValueError("cursor beyond task history")
        events = task["events"][cursor:cursor + limit]
        end = cursor + len(events)
        body = dict(task=task["task"], state=task["state"], terminal=task["state"] in TERMINAL,
                    conversation_state="closed" if rel["closed"] else "open",
                    messages=[dict(peer_seq=i, message=m) for i, m in enumerate(events, cursor + 1)],
                    next_cursor=end, more=end < len(task["events"]))
        validate("TaskPage", body)
        if self.signed_probes:
            body["nonce"] = auth["nonce"]
            requested = auth["request_message_id"]
            saved = self.db.get("received", [auth["agent"], requested])
            if (saved and saved["msg"]["kind"] == "request" and saved["msg"]["id"] == requested
                    and saved["msg"]["task"] == task["task"] and saved["msg"]["to"] == agent
                    and saved["msg"]["conversation_id"] == task["cid"]):
                body.update(request_message_id=requested, request_digest=self.wire.request_digest(saved["msg"]))
            body = self.wire.sign(agent, body)
        return body

    async def _sync(self, ctx, task):
        target = task["target"]
        card = None
        cursor = len(task["events"])
        events = []
        while True:
            self._bound(ctx)
            if ctx.role == "secretary":
                self._round(ctx)
            request = task["requests"][-1]
            token = dict(task=task["task"], agent=ctx.agent, ts=timestamp(self.clock()))
            if self.signed_probes:
                token.update(request_message_id=request["id"], nonce=uid("sync"))
            auth = self.wire.sign(ctx.agent, token)
            query = dict(task=task["task"], after_peer_seq=cursor, limit=self.page_size, auth=auth)
            try:
                if target in self.bindings:
                    page = await self._page(query)
                else:
                    for refresh in (False, True):
                        if refresh or card is None:
                            card = await self._route(ctx.agent, target, task["cid"], refresh)
                            self._bound(ctx)
                            if ctx.role == "secretary":
                                self._round(ctx)
                        try:
                            page = await self.transport.sync(card, query)
                            break
                        except NotDelivered:
                            if refresh:
                                raise
            except (PermissionError, RuntimeError) as exc:
                if task["state"] == "submitted":
                    raise OutcomeUnknown(request) from exc
                raise
            if page["task"] != task["task"]:
                raise PermissionError("unexpected task")
            if self.signed_probes:
                if page.get("nonce") != auth["nonce"]:
                    raise PermissionError("unexpected task or stale sync response")
                await self.wire.verify(target, page, requester=ctx.agent)
                if "request_message_id" not in page:
                    raise OutcomeUnknown(request)
                if (page["request_message_id"] != request["id"]
                        or page["request_digest"] != self.wire.request_digest(request)):
                    raise PermissionError("request proof mismatch")
                page = {k: v for k, v in page.items() if k not in {"nonce", "request_message_id", "request_digest", "sig"}}
            validate("TaskPage", page)
            if len(page["messages"]) > self.page_size or (page["more"] and not page["messages"]):
                raise ValueError("invalid page size")
            for entry in page["messages"]:
                event = entry["message"]
                cursor += 1
                if (entry["peer_seq"] != cursor or event["seq"] != cursor
                        or event["profile_id"] != task["profile_id"]
                        or event["task"] != task["task"] or event["to"] != ctx.agent
                        or event["from"]["agent"] != target or event["conversation_id"] != task["cid"]):
                    raise PermissionError("invalid task event")
                await self.wire.verify_message(event, ctx.agent, historical=True)
                events.append(event)
            if page["next_cursor"] != cursor or cursor > len(task["requests"]) + 1:
                raise ValueError("invalid task cursor")
            if not page["more"]:
                if (not self.signed_probes and task["state"] == "submitted"
                        and not any(event["reply_to"] == request["id"] for event in events)):
                    # A local close can win the race with receipt delivery. Only a
                    # matching durable intake row can prove acceptance in that case.
                    saved = self.db.get("received", [ctx.agent, request["id"]])
                    if not saved or saved["msg"] != request:
                        raise OutcomeUnknown(request)
                return page, events

    async def _query(self, ctx, args):
        def visible(t):
            return t.get("profile_id") and t["agent"] == ctx.agent and (ctx.role == "owner" or
                    (t["session"] == ctx.session and t["parent"] == ctx.task))
        if "task" not in args:
            return {"tasks": [dict(task=t["task"], state=t["state"], to=t["target"], profile_id=t["profile_id"])
                              for t in self.db.rows("out") if visible(t)]}
        key = [ctx.agent, args["task"]]
        task = self.db.get("out", key)
        if not task or not visible(task):
            raise ToolDenied("not_found")
        request_id = task["requests"][-1]["id"]
        try:
            page, events = await self._sync(ctx, task)
        except (ConnectionError, TimeoutError, NotDelivered) as exc:
            if task["state"] == "submitted" and not isinstance(exc, OutcomeUnknown):
                raise OutcomeUnknown(task["requests"][-1]) from exc
            raise
        self._bound(ctx)
        if ctx.role == "secretary":
            self._round(ctx)
        with self.db.transaction():
            for event in events:
                self.db.result(event, self.clock())
            task = self.db.get("out", key)
            if task["requests"][-1]["id"] != request_id:
                raise OutcomeUnknown(task["requests"][-1])
            task["accepted_id"] = request_id
            task["last_activity"] = self.clock()
            if (task["state"] in ("submitted", "working", "waiting")
                    and page["state"] in ("working", "waiting")):
                task["state"] = page["state"]
            self.db.put("out", key, task)
            if (task["state"] != page["state"] or page["next_cursor"] != len(task["events"])
                    or page["terminal"] != (task["state"] in TERMINAL)):
                raise ValueError("inconsistent snapshot")
            waiting = self._record_close(ctx.agent, task["cid"]) if page["conversation_state"] == "closed" else []
        for event in events:
            self._wake(ctx.agent, event["reply_to"], event)
            self._schedule_child(event)
        for waiting_id in waiting:
            self._wake(ctx.agent, waiting_id, _CLOSED)
        cursor = args.get("cursor", 0)
        if cursor > len(task["events"]):
            raise ValueError("cursor beyond task history")
        end = min(cursor + self.page_size, len(task["events"]))
        messages = [dict(peer_seq=i, message={k: msg[k] for k in ("id", "kind", "parts", "reply_to")})
                    for i, msg in enumerate(task["events"][cursor:end], cursor + 1)]
        return dict(task=task["task"], state=task["state"], messages=messages,
                    to=task["target"], profile_id=task["profile_id"],
                    conversation_state=page["conversation_state"],
                    next_cursor=end, more=end < len(task["events"]), terminal=task["state"] in TERMINAL)


    def active_grant(self, item):
        if (not item or item.get("scope") != "session" or item.get("revoked")
                or item.get("delivery") != "delivered" or not item["result"].get("approved")):
            return False
        rel = self.db.get("inbox", item["cid"])
        try:
            policy = self._profile(item["agent"], item.get("profile_id"))
        except PermissionError:
            return False
        return bool(rel and policy == (rel.get("version"), rel.get("generation"))
                    and rel.get("profile_id") == item["profile_id"] and not rel["closed"] and rel["expires"] > self.clock()
                    and rel["agent"] == item["agent"] and rel["session"] == item["session"])

    async def _notify(self, ctx, task, args):
        if (args["type"] == "confirm") != ("outbound" in args):
            raise ValueError("confirmation requires frozen outbound")
        if args["type"] == "confirm":
            outbound = args["outbound"]
            sender = task["request"]["from"]
            reply = (outbound["to"] == sender["agent"]
                     and outbound.get("profile_id") == sender.get("profile_id"))
            forward = (self._forwardable(task) and ctx.targets and "profile_id" in outbound
                       and permitted(ctx.targets, outbound["to"], outbound["profile_id"]))
            if not reply and not forward:
                raise PermissionError("invalid disclosure target")
        for previous in self.db.rows("pending"):
            if (previous["task"], previous["request_id"], previous["call"]) == (ctx.task, ctx.request_id, ctx.call):
                if any(previous.get(k) != v for k, v in args.items()):
                    raise ValueError("interaction conflict")
                if previous["state"] == "decided":
                    if not ctx.checkpoint:
                        with self.db.transaction():
                            self.db.delivery(previous["interaction_id"], "queued", "delivered")
                    return previous["result"]
                if previous["state"] != "pending":
                    raise PermissionError("withdrawn")
                if previous["expires"] <= self.clock():
                    raise PermissionError("expired interaction")
                interaction = previous["interaction_id"]
                if (ctx.agent, interaction) in self.waiters:
                    raise ValueError("interaction already waiting")
                break
        else:
            interaction = uid("cfm")
            previous = None
        item = dict(interaction_id=interaction, agent=ctx.agent, task=ctx.task, cid=task["cid"],
                    profile_id=task["request"]["profile_id"],
                    request_id=ctx.request_id, session=ctx.session, call=ctx.call,
                    expires=previous["expires"] if previous else self.clock() + self.owner_seconds,
                    state="pending", **args)
        if ctx.checkpoint:
            item["checkpoint"] = deepcopy(ctx.checkpoint)
        with self.db.transaction():
            scope_key = (item.get("native") or {}).get("scope_key")
            if args["type"] == "native" and scope_key and not previous:
                for grant in self.db.rows("pending"):
                    if (grant["cid"] == item["cid"] and self.active_grant(grant)
                            and grant["native"]["scope_key"] == scope_key):
                        result = dict(interaction_id=interaction, approved=True, note="")
                        self.db.put("pending", interaction, dict(item, result=result, state="decided",
                                    delivery="queued", grant=grant["interaction_id"],
                                    decided_at=timestamp(self.clock())))
                        turn = self.db.get("turn", turn_key(task))
                        self.db.put("turn", turn_key(task), dict(turn, interaction=interaction))
                        return result
            self.db.put("pending", interaction, item)
            if args["type"] != "notice":
                self.db.wait_for_owner(task, item)
        self.deadlines_changed.set()
        if args["type"] == "notice":
            return dict(interaction_id=interaction, accepted=True)
        future = self.waiters[ctx.agent, interaction] = asyncio.get_running_loop().create_future()
        try:
            result = await future
            self._round(ctx)
            if not ctx.checkpoint:
                # Direct hosts consume the answer here. Gateway tracks the next E2A response.
                with self.db.transaction():
                    self.db.delivery(interaction, "queued", "delivered")
            return result
        finally:
            self.waiters.pop((ctx.agent, interaction), None)

    async def _decide(self, ctx, args):
        validate("OwnerActionParams", args)
        interaction = args["interaction_id"]
        with self.db.transaction():
            item = self.db.get("pending", interaction)
            if not item or item["agent"] != ctx.agent or item["state"] != "pending":
                raise PermissionError("unknown or withdrawn interaction")
            rel = self.db.get("inbox", item["cid"])
            task = self.db.get("in", item["task"])
            if (self._profile(ctx.agent, item.get("profile_id")) != (rel["version"], rel["generation"])
                    or item.get("profile_id") != rel["profile_id"]
                    or rel["closed"] or rel["expires"] <= self.clock() or task["state"] != "waiting"
                    or item["expires"] <= self.clock()
                    or self.db.get("turn", turn_key(task)).get("interaction") != interaction
                    or epoch(task["request"]["task_deadline"]) <= self.clock()
                    or task["request"]["id"] != item["request_id"]):
                raise PermissionError("inactive interaction")
            scope = args.get("scope", "once")
            if scope == "session" and (item["type"] != "native" or not item["native"].get("scope_key")):
                raise PermissionError("approval is single-use")
            if item["type"] == "ask" and "answer" in args:
                result = dict(interaction_id=interaction, answer=args["answer"])
            elif item["type"] in ("native", "confirm") and "decision" in args:
                result = dict(interaction_id=interaction, approved=args["decision"] == "approve",
                              note=args.get("note", ""))
            else:
                raise ValueError("wrong decision type")
            self.db.put("pending", interaction, dict(item, state="decided", result=result, scope=scope, delivery="queued",
                                                     decided_at=timestamp(self.clock())))
            task["state"] = "working"
            self.db.put("in", task["task"], task)
        self._wake(ctx.agent, interaction, result)
        self._schedule(rel)
        return {"ok": True}


class OutcomeUnknown(ConnectionError):
    def __init__(self, msg):
        self.task = msg.get("task")
        self.message_id = msg["id"]
        super().__init__("outcome_unknown")


def failed_send(reason):
    return dict(status="failed", error=dict(reason=reason, retryable=False))


def send_result(request, event):
    base = dict(task=request["task"], to=request["to"], profile_id=request["profile_id"])
    if event is _CLOSED:
        return failed_send("conversation_closed")
    if not event:
        return dict(base, status="pending", phase="working")
    if event["kind"] == "reply":
        return dict(base, status="replied", reply=dict(kind="reply", parts=event["parts"]))
    if event["kind"] == "update":
        question = "\n".join(p["text"] for p in event["parts"] if p["type"] == "text")
        return dict(base, status="needs_input", question=question, missing=event.get("missing", []))
    return failed_send(event["reason_code"])
