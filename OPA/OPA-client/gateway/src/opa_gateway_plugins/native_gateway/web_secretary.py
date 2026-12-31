"""Read-only OPA conversations exposed through the native Web protocol."""

import asyncio
import logging
import re
import sqlite3
from datetime import datetime, timezone

from .secretary_view import PREFIX, _terminal_text

logger = logging.getLogger(__name__)
_STORE_ERRORS = (sqlite3.Error, OSError, ValueError)
PROJECT = "opa-secretary"
_STATES = {"completed": "处理结束", "closed": "已关闭", "working": "处理中",
           "waiting_confirmation": "待确认", "input_required": "待补充", "failed": "失败",
           "interrupted": "已中断", "expired": "已过期", "canceled": "已取消"}


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _session(task):
    name = _terminal_text(task.get("requester") or "OPA").replace("\n", " ")
    state = _STATES.get(task["state"], task["state"])
    updated = task["updated_at"] or 0
    return dict(session_id=PREFIX + task["id"], title=f'秘书 · {name} · {state} · {task["id"][-8:]}',
                project_id=PROJECT, project_dir="", channel_id="web", work_mode="work", mode="agent",
                status="idle", read_only=True, npc_session=True, is_processing=False,
                updated_at=_iso(updated), last_message_at=updated, last_user_message_at=updated)


def _project(tasks):
    updated = tasks[0]["updated_at"] or 0
    return dict(project_id=PROJECT, name="我的秘书", project_dir="", work_mode="work",
                pinned=False, pin_order=0, is_default=False, session_count=len(tasks),
                created_at=tasks[-1]["updated_at"] or 0, last_message_at=updated, last_user_message_at=updated,
                git=dict(enabled=False, repo_root="", status="disabled",
                         initialized_by_jiuwenswarm=False, detected_at=0))


def _text(part):
    # Meeting envelopes append machine-readable state after the human text.
    text = _terminal_text(part.get("text", ""))
    text = re.sub(r"(?im)^[ \t]*OPA-Commit[^\n]*", "", text)
    text = re.split(r'(?m)^[ \t]*(?:\x60{3}(?:json)?\s*)?\{\s*"', text, 1)[0]
    return text.strip()


def _message(direction, msg, task):
    incoming = direction == "in"
    sender = (task.get("requester") or "OPA") if incoming else "我的秘书"
    parts = [_text(part) for part in msg.get("parts", ()) if part.get("type") == "text"]
    text = "\n".join(filter(None, parts)) or "（无可展示文本）"
    if not incoming:
        # Render untrusted text literally in the assistant Markdown renderer.
        text = "\n".join("    " + line for line in text.split("\n"))
    return dict(id=f'{PREFIX}{task["id"]}:{direction}:{msg["id"]}',
                role="user" if incoming else "assistant", content=f"{_terminal_text(sender)}\n\n{text}",
                timestamp=msg.get("created_at") or _iso(task["updated_at"] or 0),
                **({} if incoming else {"event_type": "chat.final"}))


def _targets(params):
    for key, value in params.items():
        if key.endswith(("session_id", "session_ids", "project_id", "project_ids")):
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, str) and (item.startswith(PREFIX) or item == PROJECT):
                    yield item


def targets_secretary(params, session_id):
    return str(session_id).startswith(PREFIX) or any(_targets(params))


class WebSecretaryView:
    def __init__(self, store, messaging, accounts):
        self.store = store
        self.messaging = messaging
        self.accounts = accounts

    def _tasks(self, peer, task_id=None):
        uid = getattr(peer, "verified_user_id", None)
        member = self.accounts.get(uid) if uid and uid != "tui" else None
        if not member or not self.messaging or member not in self.messaging.local_accounts or not self.store:
            return None, []
        tasks = self.store.member_tasks(member, task_id, role="receiver")
        return member, [task for task in tasks if task.get("secretary_session")]

    async def extend_list(self, peer, method, params, payload):
        if (params.get("work_mode") not in (None, "", "work") or params.get("filter") == "pinned"
                or params.get("project_id") or params.get("pinned") or params.get("archived")):
            return payload
        try:
            _, tasks = await asyncio.to_thread(self._tasks, peer)
        except _STORE_ERRORS:
            logger.warning("OPA secretary history unavailable, keeping native list")
            return payload
        if tasks and method == "project.list":
            payload["projects"].append(_project(tasks))
        elif tasks and method == "session.list":
            rows = payload["sessions"]
            total = payload.get("total", len(rows))
            try:
                start = max(0, int(payload.get("offset", params.get("offset")) or 0) - total)
                slots = max(0, int(payload.get("limit", params.get("limit")) or 20) - len(rows))
            except (ValueError, TypeError, OverflowError):
                return payload
            rows.extend(_session(task) for task in tasks[start:start + slots])
            payload["total"] = total + len(tasks)
        return payload

    async def handle(self, channel, peer, rid, method, params, session_id):
        params = params or {}
        sid = params.get("session_id") or session_id or ""
        if not targets_secretary(params, session_id):
            return False

        async def reject(code, reason):
            await channel.send_response(peer, rid, ok=False, code=code, error=reason)
            return True

        project = method in ("project.get_sessions", "project.get") and params.get("project_id") == PROJECT
        if not project and (method not in ("history.get", "session.get_metadata")
                            or not str(sid).startswith(PREFIX) or params.get("subagent_id")):
            return await reject("FORBIDDEN", "秘书会话只读")
        try:
            member, tasks = await asyncio.to_thread(self._tasks, peer, None if project else sid[len(PREFIX):])
        except _STORE_ERRORS:
            return await reject("INTERNAL_ERROR", "暂时无法读取秘书记录")
        if not tasks:
            return await reject("NOT_FOUND", "未找到秘书会话")
        try:
            limit = max(1, int(params.get("limit") or 50))
            if not project:
                limit = min(200, limit)
            offset = max(0, int(params.get("offset") or 0))
            cursor = params.get("cursor")
            if method == "history.get" and cursor is not None:
                if not isinstance(cursor, str) or not re.fullmatch(r"\d{1,18}:\d{1,18}", cursor):
                    raise ValueError
                end, before = map(int, cursor.split(":"))
                if not 0 < before <= end:
                    raise ValueError
            else:
                end = before = None
        except (ValueError, TypeError, OverflowError):
            return await reject("INVALID_PARAMS", "分页参数无效")

        if method == "project.get_sessions":
            payload = dict(sessions=[_session(t) for t in tasks[offset:offset + limit]],
                           total=len(tasks), limit=limit, offset=offset)
        elif project:
            payload = _project(tasks)
        elif method == "session.get_metadata":
            payload = _session(tasks[0])
        else:
            task = tasks[0]
            try:
                rows = await asyncio.to_thread(self.store.message_page, member, task["id"], before, limit)
            except _STORE_ERRORS:
                return await reject("INTERNAL_ERROR", "暂时无法读取秘书记录")
            more = len(rows) > limit
            rows = rows[:limit]
            end = end or (rows[0][0] if rows else 0)
            meta = dict(event_type="history.message", session_id=sid, cursor=cursor, has_more=more,
                        next_cursor=f"{end}:{rows[-1][0]}" if more else None,
                        snapshot_id=f"{sid}:{end}", snapshot_end=end)
            await channel.send_response(peer, rid, ok=True, payload=dict(accepted=True, session_id=sid))
            for _, direction, msg in rows:
                await channel.send_event(peer, "history.message", dict(meta, message=_message(direction, msg, task)))
            await channel.send_event(peer, "history.message", dict(meta, status="done"))
            return True
        await channel.send_response(peer, rid, ok=True, payload=payload)
        return True
