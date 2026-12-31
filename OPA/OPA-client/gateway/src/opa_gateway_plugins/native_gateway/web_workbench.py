"""Account-scoped Workbench RPC over the existing authenticated Web channel."""

import asyncio
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from opa_service.secretary_permissions import read_object
from opa_service.state_store import SKILL_TOOLS

from ..calendars.agenda_reader import calendar_month
from .web_secretary import WebSecretaryView, _message, _session


class Workbench:
    def __init__(self, service, accounts):
        self.service = service
        self.accounts = accounts

    def _queues(self, host):
        if self.service.confirmations is not None:
            yield self.service.confirmations, self.service.accepts_secretary_updates
        for run in host.bookings() if host else ():
            if run.page.card:
                yield run.page.confirm, run.page.active

    def _secretary(self, uid, data):
        view = WebSecretaryView(self.service.state_store, self.service.messaging, self.accounts)
        key = data.get("task")
        if key is not None and (not isinstance(key, str) or not key):
            raise ValueError("Invalid task")
        member, tasks = view._tasks(SimpleNamespace(verified_user_id=uid), key)
        if key is None:
            return {"sessions": [dict(_session(t), task=t["id"]) for t in tasks]}
        if not tasks:
            raise PermissionError
        before = data.get("before")
        if before is not None and (type(before) is not int or not 0 < before < 2**63):
            raise ValueError("Invalid cursor")
        rows = view.store.message_page(member, key, before, 50)
        return {"messages": [_message(d, m, tasks[0]) for _, d, m in reversed(rows[:50])],
                "before": rows[49][0] if len(rows) > 50 else None}

    async def call(self, uid, operation, data):
        owner = self.accounts.get(uid) if uid and uid != "tui" else None
        if not owner or not isinstance(data, dict):
            raise PermissionError
        host = getattr(self.service, "meeting_host", None)
        if host and host.account != owner:
            host = None
        if operation in ("skill_tools", "save_skill_tools"):
            store = self.service.state_store
            if store is None:
                raise PermissionError
            if operation == "save_skill_tools":
                await asyncio.to_thread(store.save_skill_tools, owner, data)
            return {"tools": SKILL_TOOLS, "enabled": await asyncio.to_thread(store.skill_tools, owner)}
        if operation == "state":
            now = asyncio.get_running_loop().time()
            cards = [item.card for queue, active in self._queues(host)
                     for item in queue.pending.values() if item.card["owner"] == owner
                     and not item.future.done() and item.deadline > now and active(item.card["task"])]
            policy = getattr(self.service, "_secretary_policy", None)
            agent = bool(policy and policy.owner == owner)
            runs = host.bookings() if host else []
            requests = {r.page.card["id"]: r.plan.copy() for r in runs if r.page.card}
            bookings = [dict(plan=r.plan.copy(), status=r.page.status) for r in reversed(runs)
                        if r.page.start.is_set() or r.guest_task]
            return dict(owner=owner, pending=cards, agent_booking=agent,
                        plan=host.plan.copy() if host else None,
                        meeting_requests=requests, bookings=bookings,
                        time_window=host.time_window() if host else None,
                        skill=policy.skill.name if agent else host.skill_name if host else None,
                        meeting_request=host.page.card["id"] if host and host.page.card else None,
                        can_start=bool(host and host.can_start()), editable_title=bool(host and host.editable_title),
                        status=host.page.status if host else "")
        if operation == "decide":
            for queue, active in self._queues(host):
                item = queue.pending.get(data.get("id"))
                if item and item.card["owner"] == owner and item.card["subject_digest"] == data.get("digest"):
                    await queue.decide(item.card["id"], owner, data.get("decision"), data.get("note"), active)
                    return {"accepted": True}
            raise PermissionError
        if operation == "secretary":
            return await asyncio.to_thread(self._secretary, uid, data)
        if operation == "calendar":
            if getattr(self.service, "principal", None) is not None or os.getenv("OPA_WORKSPACE_HOME"):
                # Legacy sessions without an authenticated revision cannot open a workspace.
                from .owner_views import month_view
                principal = getattr(self.service, "principal", None)
                if not principal or principal.username != owner or set(data) != {"month"}:
                    raise PermissionError("calendar requires a verified owner")
                result = await month_view(principal, data["month"])
                if not result["configured"]:
                    raise ValueError("Missing calendar")
                return result
            directory = host.calendar if host else None
            if directory is None and os.getenv("OPA_SECRETARY_OWNER") == owner and os.getenv("OPA_SECRETARY_PERMISSIONS"):
                path = Path(os.environ["OPA_SECRETARY_PERMISSIONS"])
                configured = read_object(path)["workspaces"].get(owner)
                if configured:
                    directory = (path.parent / configured).resolve()
            if not directory:
                raise ValueError("Missing calendar")
            return {"events": await asyncio.to_thread(calendar_month, directory, owner, data.get("month"))}
        if operation == "book" and host:
            return await host.start_booking(data)
        raise PermissionError


def register_workbench(service, channel, accounts):
    view = Workbench(service, accounts)

    async def handle(ws, req_id, params, session_id):
        try:
            payload = await view.call(getattr(ws, "verified_user_id", None),
                                      params.get("operation"), params.get("data", {}))
        except PermissionError:
            await channel.send_response(ws, req_id, ok=False, code="FORBIDDEN",
                                        error="账号无权操作，或请求已失效")
        except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error):
            await channel.send_response(ws, req_id, ok=False, code="INVALID_PARAMS",
                                        error="请检查日历配置、授权范围和请求内容")
        else:
            await channel.send_response(ws, req_id, ok=True, payload=payload)

    channel.register_method("opa.workbench", handle, local_only=True)
