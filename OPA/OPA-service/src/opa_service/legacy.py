"""OPA tool dispatch and reversible task lifecycle."""
import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import hmac
from html import unescape
import logging
import os
import json
import re
from typing import Protocol
from uuid import uuid4

from .confirmation import canonical_json
from .state_store import SKILL_TOOLS
from .secretary_permissions import SecretaryPolicy
from .task_view import TERMINAL_STATES, external_text, task_message, task_summary


class ReversibleDelivery(Protocol):
    async def apply(self, task_id: str) -> None: ...
    async def rollback(self, task_id: str) -> None: ...


class DeliveryRouter(Protocol):
    async def prepare(self, card: dict, operation: dict) -> ReversibleDelivery:
        """Resolve an allowlisted operation without making external changes.

        Rollback must be idempotent, including after ambiguous or failed apply.
        """


@dataclass
class Task:
    owner: str
    target: str
    delivery: ReversibleDelivery | None
    state: str
    worker: asyncio.Task | None = None
    notices: list[dict] = field(default_factory=list)
    result: dict | None = None
    requester: str | None = None
    origin_session: str | None = None
    turn_output: dict | None = None
    secretary_session: str | None = None
    approved_action: tuple[str, str] | None = None


@dataclass
class PendingDecision:
    task_id: str
    subject: str
    future: asyncio.Task
    expiry: asyncio.TimerHandle


class LegacyOPAService:
    def __init__(self, directory, router: DeliveryRouter, *, registry_credentials=None, state_store=None):
        if os.environ.get("OPA_DISABLE_LEGACY") == "1":
            raise RuntimeError("Legacy OPA is disabled. Configure collaboration mode.")
        self.directory = directory
        self.router = router
        self.registry_credentials = registry_credentials
        self.state_store = state_store
        self.messaging = None
        self.confirmations = None
        self._credentials = {}
        self._secretary_tasks = {}
        self._secretary_reply_routes = {}
        self._secretary_policy = SecretaryPolicy.from_environment()
        self._requests = {}
        self._pending: dict[tuple[str, str], PendingDecision] = {}
        self._tasks: dict[str, Task] = {}
        self._lock = asyncio.Lock()

    def has_session(self, session, user):
        return (session, user) in self._credentials

    def bind_session(self, session: str, user: str, token: str) -> None:
        """Called by trusted Gateway task dispatch, never by a model tool."""
        if not all(isinstance(value, str) and value for value in (session, user, token)):
            raise ValueError("Session, user and credential required")
        self._credentials[session, user] = hashlib.sha256(token.encode()).digest()

    def bind_secretary(self, session: str, user: str, token: str, task_id: str, *, reply=None) -> None:
        """Bind a secretary to a task after trusted Gateway dispatch."""
        task = self._tasks.get(task_id)
        if task is None or not isinstance(user, str) or task.target.lower() != user.lower():
            raise PermissionError("Secretary does not represent the task recipient")
        if task.secretary_session is not None and session != task.secretary_session:
            raise PermissionError("Secretary session does not match this task")
        if (session, user) in self._secretary_tasks:
            raise ValueError("Secretary session is already active")
        self.bind_session(session, user, token)
        self._secretary_tasks[session, user] = task_id
        logging.getLogger(__name__).info("OPA secretary bound task=%s session=%s", task_id, session)
        if reply is not None:
            self._secretary_reply_routes[session, user] = reply

    def bind_request(self, session, user, token, text):
        self._authenticate(session, user, token)
        if not self._secretary_policy:
            return
        key = session, user
        task_id = self._secretary_tasks[key]
        task = self._tasks[task_id]
        if session != (task.secretary_session or f"opa-{task_id}") or key in self._requests:
            raise PermissionError("Invalid secretary binding")
        # AG-UI prepends local instructions. Verify the complete, canonical wrapper
        # against the authenticated task before giving any bytes to the Skill.
        _, marker, suffix = text.partition("<opa-external ")
        text = marker + suffix
        body = unescape(text.partition("\n")[2].rpartition("\n")[0])
        if text != external_text(body, kind="request", sender=task.requester, task=task_id):
            raise PermissionError("Invalid secretary request envelope")
        self._requests[key] = body

    def _subject(self, session, user, token):
        self._authenticate(session, user, token)
        policy = self._secretary_policy
        key = session, user
        if not policy:
            raise PermissionError("Skill commands disabled")
        if key in self._secretary_tasks:
            task = self._tasks[self._secretary_tasks[key]]
            if (key not in self._requests or task.state != "running" or task.turn_output is not None
                    or task.target != policy.owner or not task.requester):
                raise PermissionError("Inactive Skill binding")
            return "secretary", task.requester
        if (self.messaging is None or self.messaging.identities.get(user) != policy.owner
                or policy.owner not in self.messaging.local_accounts):
            raise PermissionError("Owner identity mismatch")
        return "owner", policy.owner

    def command_guide(self, session, user, token):
        subject = self._subject(session, user, token)
        return self._secretary_policy.command_guide(*subject)

    def allows_commands(self, session, user, token):
        try:
            subject = self._subject(session, user, token)
            return bool(self._secretary_policy.scope(*subject)[1]["commands"])
        except (OSError, KeyError, TypeError, ValueError, PermissionError):
            return False

    async def _confirm(self, key, task_id, task, arguments, on_pending):
        """A native ClientTool pause can expire before a human responds. Poll the same request."""
        if self.confirmations is None:
            raise PermissionError("No confirmation service")
        subject = canonical_json(arguments)
        pending = self._pending.get(key)
        if pending is None:
            future = asyncio.create_task(self.confirmations.request(
                task_id, task, deepcopy(arguments), reply=self._secretary_reply_routes.get(key),
                on_pending=on_pending))
            timer = asyncio.get_running_loop().call_later(
                self.confirmations.timeout + 15, self._cancel_confirmation, key)
            pending = self._pending[key] = PendingDecision(task_id, subject, future, timer)
        if pending.task_id != task_id or pending.subject != subject:
            raise PermissionError("Another confirmation is pending")
        done, _ = await asyncio.wait({pending.future}, timeout=10)
        if not done:
            return {"decision": "pending", "hint": "Repeat the identical tool call to retrieve this decision."}
        if self._pending.get(key) is not pending:
            raise PermissionError("Confirmation no longer active")
        del self._pending[key]
        pending.expiry.cancel()
        return pending.future.result()

    def _cancel_confirmation(self, key):
        pending = self._pending.pop(key, None)
        if pending:
            pending.expiry.cancel()
            pending.future.cancel()

    async def _command(self, session, user, token, arguments, on_pending):
        policy = self._secretary_policy
        key = session, user
        subject = self._subject(session, user, token)
        role, requester = subject
        scope = policy.authorize(*subject, arguments)
        mode = scope[1]["access"]
        action = {"tool": "run_skill_command", "params": deepcopy(arguments)}
        bound = self._secretary_tasks.get(key)
        task = self._tasks.get(bound)
        if mode == "delegated":
            if task is None or task.approved_action != (session, canonical_json(action)):
                raise PermissionError("Missing exact task-scoped approval")
        if mode == "confirm":
            task_id = bound or (self._pending[key].task_id if key in self._pending else "cmd_" + uuid4().hex)
            local = task or Task(policy.owner, policy.owner, None, "running")
            outcome = await self._confirm(key, task_id, local, {
                "purpose": "action", "action": action, "summary": json.dumps(arguments, ensure_ascii=False, sort_keys=True)
            }, on_pending)
            if outcome.get("decision") != "approve" or not outcome.get("signed_confirmation"):
                return outcome

        def check():
            if (subject != self._subject(session, user, token) or bound != self._secretary_tasks.get(key)
                    or scope != policy.authorize(*subject, arguments)):
                raise PermissionError("Skill authorization changed")
        check()
        if mode == "delegated":
            task.approved_action = None
        result = await policy.execute(scope, arguments, dict(
            owner=policy.owner, role=role, requester=requester, request=self._requests.get(key),
            approved=mode in {"confirm", "delegated"}))
        check()
        return result

    def unbind_secretary(self, session, user):
        self._cancel_confirmation((session, user))
        self._requests.pop((session, user), None)
        self._secretary_tasks.pop((session, user), None)
        self._secretary_reply_routes.pop((session, user), None)
        self._credentials.pop((session, user), None)

    def accepts_secretary_updates(self, task_id):
        if any(item.task_id == task_id and key not in self._secretary_tasks for key, item in self._pending.items()):
            return True
        task = self._tasks.get(task_id)
        return task is not None and task.state in {"running", "completed", "input_required"}

    def open_incoming_task(self, requester, recipient, *, principal=None, task_id=None, origin_session=None):
        task_id = task_id or uuid4().hex
        if task_id in self._tasks:
            raise ValueError("OPA task already exists")
        self._tasks[task_id] = Task(principal or requester, recipient, None, "running",
                                   requester=requester, origin_session=origin_session)
        self.save_incoming_task(task_id, "starting")
        return task_id

    def save_incoming_task(self, task_id, state=None):
        if self.state_store is None:
            return
        task = self._tasks[task_id]
        body = {"target": task.target, "requester": task.requester, "notices": task.notices,
                "result": task.result, "secretary_session": task.secretary_session or f"opa-{task_id}"}
        if task.origin_session is not None:
            body["origin_session"] = task.origin_session
        self.state_store.save_task(task.target, task_id, "receiver", state or task.state, body)

    def finish_incoming_task(self, task_id, state):
        task = self._tasks[task_id]
        if task.state != "closed":
            task.state = state
        if task.state != "input_required":
            task.approved_action = None
        self.save_incoming_task(task_id)
        if self.confirmations is not None:
            self.confirmations.cancel_task(task_id)

    async def stop_incoming_tasks(self):
        for key in list(self._pending):
            self._cancel_confirmation(key)
        awaiting_input = [(task_id, task.target) for task_id, task in self._tasks.items()
                          if task.delivery is None and task.state == "input_required"
                          and (task.worker is None or task.worker.done())]
        workers = [task.worker for task in self._tasks.values()
                   if task.delivery is None and task.worker is not None and not task.worker.done()]
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if self.messaging is not None:
            for task_id, recipient in awaiting_input:
                self.finish_incoming_task(task_id, "interrupted")
                await self.messaging.delivery.close_session(task_id, recipient, "interrupted")

    def _authenticate(self, session, user, token):
        expected = self._credentials.get((session, user))
        if not isinstance(token, str) or not expected or not hmac.compare_digest(
            expected, hashlib.sha256(token.encode()).digest()
        ):
            raise PermissionError("Invalid OPA session credential")

    def allowed_tools(self, member, role):
        if self.state_store is None:
            return SKILL_TOOLS[role]
        return self.state_store.skill_tools(member)[role]

    async def dispatch(self, *, session, user, token, tool, arguments, on_pending=None):
        self._authenticate(session, user, token)
        if not isinstance(arguments, dict):
            raise ValueError("Expected tool arguments object")
        secretary_task = self._secretary_tasks.get((session, user))
        role = "secretary" if secretary_task else "owner"
        member = (self._tasks[secretary_task].target if secretary_task
                  else getattr(self.messaging, "identities", {}).get(user, user))
        if tool in SKILL_TOOLS[role] and tool not in self.allowed_tools(member, role):
            raise PermissionError("Tool disabled for this role")
        if tool == "run_skill_command":
            return await self._command(session, user, token, deepcopy(arguments), on_pending)
        if secretary_task:
            task = self._tasks[secretary_task]
            if task.turn_output is not None:
                raise ValueError("Secretary turn already has an outcome")
            if tool == "opa_notify":
                if not self.accepts_secretary_updates(secretary_task):
                    raise PermissionError("Task is inactive")
                if not self.allows_commands(session, user, token):
                    if self.confirmations is None:
                        raise ValueError("Task is not accepting confirmation requests")
                    return await self.confirmations.request(
                        secretary_task, task, arguments, reply=self._secretary_reply_routes.get((session, user)),
                        on_pending=on_pending)
                arguments = deepcopy(arguments)
                task.approved_action = None
                result = await self._confirm((session, user), secretary_task, task, arguments, on_pending)
                if result.get("decision") == "approve" and result.get("signed_confirmation"):
                    self._authenticate(session, user, token)
                    if self._secretary_tasks.get((session, user)) != secretary_task or task.state != "running":
                        raise PermissionError("Task no longer active")
                    task.approved_action = (session, canonical_json(arguments["action"]))
                return result
            return await self._secretary_outcome(secretary_task, tool, arguments)
        if tool == "opa_find":
            return await self._find(arguments)
        if tool == "opa_send" and {"to", "parts"} <= arguments.keys() <= {"to", "parts", "wait_ms", "task"}:
            if self.messaging is None:
                raise ValueError("OPA message delivery is unavailable")
            wait_ms = arguments.get("wait_ms")
            if "wait_ms" in arguments and (type(wait_ms) is not int or not 0 <= wait_ms <= 30000):
                raise ValueError("wait_ms must be an integer from 0 to 30000")
            try:
                reply = await self.messaging.send(user, arguments["to"], arguments["parts"],
                                                wait_ms=wait_ms, session=session, task_id=arguments.get("task"))
            except TimeoutError as exc:
                raise RuntimeError("OPA delivery timed out") from exc
            if isinstance(reply, dict):
                return reply if "status" in reply else {"status": "delivered", **reply}
            return {"status": "delivered", "reply": reply}
        if tool == "opa_send" and {"to", "operation"} <= arguments.keys() <= {"to", "operation", "confirm"}:
            return await self._send(user, **arguments)
        if tool == "opa_task" and arguments.keys() <= {"task"}:
            async with self._lock:
                selected = arguments.get("task")
                if arguments and (not isinstance(selected, str) or not selected):
                    raise ValueError("OPA task ID required")
                stored = self.state_store.member_tasks(user, selected) if self.state_store is not None else []
                tasks = {(item["id"], item["role"]): item for item in stored}
                for key, task in self._tasks.items():
                    if task.delivery is not None and task.owner == user and (selected is None or key == selected):
                        tasks[key, "requester"] = {"id": key, "target": task.target,
                                                   "role": "requester", "state": task.state}
                if not arguments:
                    return {"tasks": [task_summary(item) for item in tasks.values()
                                      if item["state"] not in TERMINAL_STATES]}
                record = tasks.get((selected, "requester")) or tasks.get((selected, "receiver"))
                member = user
                if record is None and self.messaging is not None and self.state_store is not None:
                    account = self.messaging.identities.get(user)
                    if account and account in self.messaging.local_accounts:
                        receiver = self.state_store.member_tasks(account, selected, role="receiver")
                        if receiver:
                            record, = receiver
                            member = account
                if record is None:
                    raise KeyError("OPA task not found")
                messages = self.state_store.task_messages(member, selected) if self.state_store is not None else []
                return {**task_summary(record),
                        **({"secretary_session": record["secretary_session"]} if record.get("secretary_session") else {}),
                        "messages": [task_message(direction, message) for direction, message in messages]}
        if tool == "opa_close":
            task_id, reason = self._close_args(arguments)
            if self.messaging is not None:
                if self.state_store.member_tasks(user, task_id, role="requester"):
                    return await self.messaging.close(user, task_id, reason)
            return await self._close(user, task_id)
        raise ValueError("Unknown OPA tool or invalid arguments")

    async def _find(self, arguments):
        fields = arguments.keys() - {"limit"}
        limit = arguments.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("OPA search limit must be an integer from 1 to 100")
        if fields == {"name"}:
            return {"agent": await self.directory.find_account(arguments["name"])}
        if fields == {"query"}:
            query = arguments["query"]
            if isinstance(query, str) and query.strip():
                return {"candidates": await self.directory.search(query.strip(), limit)}
        raise ValueError("opa_find requires either a name or a nonempty query")

    async def _secretary_outcome(self, bound, tool, arguments):
        task = self._tasks[bound]
        if task.turn_output is not None:
            raise ValueError("Secretary turn already has an outcome")
        if tool == "opa_close":
            task_id, reason = self._close_args(arguments)
            if task_id != bound:
                raise PermissionError("Secretary may only close the bound task")
            task.turn_output = {"kind": "close", "state": "completed", "reason": reason}
            return {"task": task_id, "state": "completed"}
        if tool == "opa_ask":
            return await self._record_secretary_update(bound, tool, arguments)
        raise PermissionError("Tool unavailable to this secretary session")

    async def _record_secretary_update(self, task_id, tool, arguments):
        if not {"question"} <= arguments.keys() <= {"question", "missing"}:
            raise ValueError("Expected question and optional missing information")
        question = arguments["question"]
        if not isinstance(question, str) or not question.strip() or len(question) > 8000:
            raise ValueError("Expected a nonempty question")
        missing = arguments.get("missing", [])
        if not isinstance(missing, list) or not all(
            isinstance(item, dict) and item.keys() == {"path", "required", "schema"}
            and isinstance(item["path"], str) and re.fullmatch(r"(?:/(?:[^~/]|~[01])*)*", item["path"])
            and type(item["required"]) is bool and isinstance(item["schema"], dict)
            for item in missing
        ):
            raise ValueError("Invalid structured missing fields")
        async with self._lock:
            task = self._tasks[task_id]
            if task.state not in {"running", "completed", "input_required"}:
                raise ValueError("Task is not accepting secretary updates")
            task.notices.append({"tool": tool, **deepcopy(arguments)})
            task.turn_output = {"kind": "update", "state": "input_required", "question": question,
                                "missing": deepcopy(missing)}
            task.state = "input_required"
            if task.delivery is None:
                self.save_incoming_task(task_id)
            return {"sent": True}

    @staticmethod
    def _close_args(arguments):
        field = "task" if "task" in arguments else "task_id"
        if not {field} <= arguments.keys() <= {field, "reason"}:
            raise ValueError("OPA close requires a task")
        task, reason = arguments[field], arguments.get("reason", "")
        if not isinstance(task, str) or not task or not isinstance(reason, str) or len(reason) > 8000:
            raise ValueError("Invalid OPA close arguments")
        return task, reason

    async def _send(self, user, to, operation, confirm=False):
        if type(confirm) is not bool or not isinstance(operation, dict):
            raise ValueError("Invalid operation or confirmation option")
        card = await self.directory.find_account(to)
        if not card or not card["data"].get("supportedInterfaces"):
            raise ValueError("OPA target has no active route")
        delivery = await self.router.prepare(card, operation)
        task_id = uuid4().hex
        task = Task(user, to, delivery, "waiting_confirmation")
        async with self._lock:
            self._tasks[task_id] = task
            if not confirm:
                self._start(task_id, task)
            return {"id": task_id, "state": task.state}

    def _owned_task(self, user, task_id):
        if not isinstance(task_id, str):
            raise ValueError("Task ID required")
        task = self._tasks.get(task_id)
        if task is None or task.owner != user:
            raise KeyError("OPA task not found")
        return task

    async def decide(self, *, principal, task_id, approved):
        """Called by the Gateway's authenticated owner confirmation surface."""
        if type(approved) is not bool:
            raise ValueError("Approval decision must be boolean")
        async with self._lock:
            task = self._owned_task(principal, task_id)
            if task.state != "waiting_confirmation":
                raise ValueError("OPA task is not awaiting confirmation")
            if approved:
                self._start(task_id, task)
            else:
                task.state = "rejected"
            return {"id": task_id, "state": task.state}

    def _start(self, task_id, task):
        task.state = "running"
        task.worker = asyncio.create_task(self._apply(task_id, task))

    async def _apply(self, task_id, task):
        try:
            await task.delivery.apply(task_id)
        except Exception:
            async with self._lock:
                if task.state == "running":
                    task.state = "failed"
        else:
            async with self._lock:
                if task.state == "running":
                    task.state = "completed"

    async def _close(self, user, task_id):
        async with self._lock:
            task = self._owned_task(user, task_id)
            if self.confirmations is not None:
                self.confirmations.cancel_task(task_id)
            if task.delivery is None:
                task.state = "closed"
                self.save_incoming_task(task_id)
                if task.worker is not None and asyncio.current_task() is not task.worker:
                    task.worker.cancel()
                return {"id": task_id, "state": task.state}
            if task.state in {"waiting_confirmation", "rejected", "closed"}:
                task.state = "closed"
                return {"id": task_id, "state": task.state}
            if task.state != "closing":
                execution = task.worker if task.state in {"running", "input_required"} else None
                task.state = "closing"
                task.worker = asyncio.create_task(self._rollback(task_id, task, execution))
            rollback = task.worker
        await asyncio.shield(rollback)
        return {"id": task_id, "state": task.state}

    async def _rollback(self, task_id, task, execution):
        if execution is not None:
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        try:
            await task.delivery.rollback(task_id)
        except Exception:
            state = "rollback_failed"
        else:
            state = "closed"
        async with self._lock:
            task.state = state
