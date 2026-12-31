"""Read-only projection of a member's OPA receiver tasks for the TUI."""

import re


PREFIX = "opa-secretary-"


def _terminal_text(value):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", str(value))


class SecretaryView:
    def __init__(self, store, messaging):
        self.store = store
        self.messaging = messaging

    def _member(self, principal):
        if self.messaging is None or self.store is None:
            return None
        account = self.messaging.identities.get(principal or "tui")
        return account if account in self.messaging.local_accounts else None

    def sessions(self, principal):
        member = self._member(principal)
        if member is None:
            return []
        return [{
            "session_id": PREFIX + task["id"],
            "title": f'OPA secretary · {_terminal_text(task.get("requester") or "OPA")} · {task["state"]}',
            "channel_id": "tui",
            "last_message_at": task["updated_at"],
            "read_only": True,
        } for task in self.store.member_tasks(member, role="receiver") if task.get("secretary_session")]

    def preview(self, principal, session, count):
        member = self._member(principal)
        if member is None or not session.startswith(PREFIX):
            return None
        task_id = session[len(PREFIX):]
        matches = self.store.member_tasks(member, task_id, role="receiver")
        if not matches or not matches[0].get("secretary_session"):
            return None
        task = matches[0]
        messages = [{
            "role": "assistant",
            "content": f'Status: {task["state"]} · Secretary session: {task["secretary_session"]}',
        }]
        for direction, message in self.store.task_messages(member, task_id)[-count:]:
            content = "\n".join(_terminal_text(part["text"]) for part in message["parts"]
                                if part.get("type") == "text")
            if content:
                messages.append({"role": "user" if direction == "in" else "assistant", "content": content})
        return {"session_id": session, "preview_messages": messages}
