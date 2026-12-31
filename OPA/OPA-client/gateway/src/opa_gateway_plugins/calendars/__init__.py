"""Read the signed-in owner's published Workspace month view."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
import re


def instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("missing timezone")
    return parsed


BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class CalendarIdentity:
    org: str
    username: str
    agent: str
    revision: str

    @property
    def address(self):
        return f"{self.username}/{self.agent}@{self.org}"


class NotConfigured(PermissionError):
    pass


def workspace_tool_enabled(tool):
    """Apply the explicit calendar switch to every operation on the same data."""
    if os.getenv("OPA_CALENDAR_PROVIDER") != "off":
        return True
    return tool["id"] != "calendar" and not any(
        op.get("view") == "month" for op in tool["operations"].values())


def calendar_for(identity: CalendarIdentity):
    from ..workspace import binding, catalog, home

    try:
        if os.getenv("OPA_CALENDAR_PROVIDER") == "off" or not home():
            raise NotConfigured()
        plan = binding(identity)
        if not plan or not any(op.get("view") == "month"
                for tool in catalog(plan, identity.agent, "view")["tools"].values()
                for op in tool["operations"].values()):
            raise NotConfigured()
    except NotConfigured:
        raise
    except Exception:
        raise PermissionError("calendar configuration unavailable") from None
    return WorkspaceCalendar(identity, plan)


@dataclass(frozen=True)
class WorkspaceCalendar:
    identity: CalendarIdentity
    plan: dict
    name = "workspace"

    async def month(self, month: str) -> list[dict]:
        from ..workspace.actions import public_view

        if not isinstance(month, str) or not re.fullmatch(r"[1-9]\d{3}-(0[1-9]|1[012])", month):
            raise ValueError("invalid month")
        first = datetime.fromisoformat(month + "-01T00:00:00+08:00")
        following = (first + timedelta(days=32)).replace(day=1)
        try:
            async with asyncio.timeout(7):
                data = await asyncio.to_thread(public_view, self.identity, self.plan, "month", {"month": month})
            return self._events(data["events"], first, following)
        except Exception:
            # A tool error may include private event details or workspace paths.
            raise PermissionError("calendar view unavailable") from None

    @staticmethod
    def _events(rows, first, following):
        if not isinstance(rows, list):
            raise ValueError()
        events = []
        for row in rows:
            start, end = instant(row["start"]), instant(row["end"])
            if (start >= end or not all(isinstance(row[k], str) for k in ("id", "title", "organizer"))
                    or not isinstance(row["participants"], list)
                    or not all(isinstance(p, str) for p in row["participants"])):
                raise ValueError("invalid calendar event")
            if start < following and end > first:
                events.append(dict(id=row["id"], title=row["title"], organizer=row["organizer"],
                                   participants=row["participants"], start=start.astimezone(BEIJING).isoformat(),
                                   end=end.astimezone(BEIJING).isoformat()))
        return sorted(events, key=lambda e: (instant(e["start"]), e["id"]))
