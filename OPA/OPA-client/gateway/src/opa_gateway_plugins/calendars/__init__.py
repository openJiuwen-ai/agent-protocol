"""Gateway calendar plugin contract. Only trusted host code selects the identity and binding."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib.metadata import entry_points
import json
import os
from pathlib import Path
import re
from typing import Protocol

def instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("missing timezone")
    return parsed


BEIJING = timezone(timedelta(hours=8))
GROUP = "opa_tool.calendars.v1"


@dataclass(frozen=True)
class CalendarIdentity:
    org: str
    username: str
    agent: str
    revision: str

    @property
    def address(self):
        return f"{self.username}/{self.agent}@{self.org}"


class Provider(Protocol):
    """Each factory returns a lightweight adapter bound to one calendar."""
    capabilities: frozenset[str]

    async def month(self, month: str) -> list[dict]: ...
    async def free(self, start: str, end: str, minutes: int) -> list[dict]: ...
    async def put(self, event: dict, source_ref: str | None) -> None: ...
    async def get(self, event_id: str) -> dict: ...


class NotConfigured(PermissionError):
    pass


@contextmanager
def plugin_boundary(message="calendar provider unavailable"):
    # A vendor error may contain a bearer token, private event titles or a remote URL.
    try:
        yield
    except Exception:
        raise PermissionError(message) from None


def workspace_tool_enabled(tool):
    """Apply the explicit calendar switch to every operation on the same data."""
    if os.getenv("OPA_CALENDAR_PROVIDER") != "off":
        return True
    return tool["id"] != "calendar" and not any(
        op.get("view") == "month" for op in tool["operations"].values())


def calendar_for(identity: CalendarIdentity):
    try:
        return _resolve(identity)
    except NotConfigured:
        raise
    except Exception:
        raise PermissionError("calendar configuration unavailable") from None


def _resolve(identity):
    from ..workspace import binding, catalog, home

    name = os.getenv("OPA_CALENDAR_PROVIDER")
    bindings = os.getenv("OPA_CALENDAR_BINDINGS")
    if name == "off":
        raise NotConfigured()
    if home():
        plan = binding(identity)
        if not plan or not any(op.get("view") == "month"
                for t in catalog(plan, identity.agent, "view")["tools"].values() for op in t["operations"].values()):
            raise NotConfigured()

        class PersonalView:
            capabilities = frozenset({"month"})

            async def month(self, month):
                from ..workspace.actions import public_view
                data = await asyncio.to_thread(public_view, identity, plan, "month", {"month": month})
                return data["events"]

        return CalendarClient(identity.agent, "workspace", PersonalView())
    if bindings is not None:
        path = Path(bindings)
        if not path.is_absolute() or not identity.revision:
            raise PermissionError("calendar binding requires a trusted file and account revision")
        row = json.loads(path.read_text("utf-8-sig")).get(identity.address)
        if row is None:
            raise NotConfigured()
        if (row["revision"] != identity.revision or not isinstance(row["connection"], str)
                or not row["connection"].strip()):
            raise PermissionError("calendar binding mismatch")
        name = row["provider"]
        if name in ("agenda", "mock", "off") or not re.fullmatch("[a-z][a-z0-9_-]{0,63}", name):
            raise PermissionError("invalid plugin name")
        matches = list(entry_points(group=GROUP, name=name))
        if len(matches) != 1:
            raise PermissionError("expected one installed calendar plugin")
        with plugin_boundary():
            provider = matches[0].load()(identity, row["connection"])
    else:
        raise NotConfigured()
    return CalendarClient(identity.agent, name, provider)


def source_ref(event):
    """The content reference used by agenda.py. It confers no authorization."""
    def micros(key):
        return (instant(event[key]) - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)

    parts = [event["id"], event["title"], event["organizer"], sorted(set(event["participants"])),
             micros("start"), micros("end")]
    return sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[:32]


@dataclass(frozen=True)
class CalendarClient:
    owner: str
    name: str
    provider: Provider

    def require(self, *operations):
        with plugin_boundary():
            capabilities = self.provider.capabilities
            if not isinstance(capabilities, frozenset):
                raise TypeError()
        if not set(operations).issubset(capabilities):
            raise PermissionError("unsupported calendar operation")

    async def month(self, month):
        self.require("month")
        if not isinstance(month, str) or not re.fullmatch(r"[1-9]\d{3}-(0[1-9]|1[012])", month):
            raise ValueError("invalid month")
        first = datetime.fromisoformat(month + "-01T00:00:00+08:00")
        following = (first + timedelta(days=32)).replace(day=1)
        with plugin_boundary("calendar view unavailable" if self.name == "workspace" else "calendar provider unavailable"):
            async with asyncio.timeout(7):
                rows = await self.provider.month(month)
            return self._events(rows, first, following)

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

    async def free(self, start, end, minutes):
        self.require("free")
        if type(minutes) is not int or not 1 <= minutes <= 1440 or not timedelta() < end - start <= timedelta(days=31):
            raise ValueError("invalid availability request")
        with plugin_boundary():
            async with asyncio.timeout(15):
                rows = await self.provider.free(start.isoformat(), end.isoformat(), minutes)
            return self._windows(rows, start, end, minutes)

    @staticmethod
    def _windows(rows, start, end, minutes):
        if not isinstance(rows, list):
            raise ValueError()
        windows = []
        for row in rows:
            lo, hi = instant(row["start"]), instant(row["end"])
            if not start <= lo < hi <= end or hi - lo < timedelta(minutes=minutes):
                raise PermissionError("invalid availability response")
            windows.append(dict(start=lo.isoformat(), end=hi.isoformat()))
        return windows

    async def write(self, event, source=None):
        self.require("put", "get")
        if (set(event) != {"id", "title", "organizer", "participants", "start", "end"}
                or not all(isinstance(event[k], str) and event[k] for k in ("id", "title", "organizer"))
                or not isinstance(event["participants"], list)
                or not all(isinstance(p, str) and p for p in event["participants"])
                or event["participants"] != sorted(set(event["participants"]))
                or not timedelta() < instant(event["end"]) - instant(event["start"]) <= timedelta(days=31)):
            raise PermissionError("invalid calendar write")
        ref = source_ref(event)
        if (self.owner not in event["participants"] or event["organizer"] not in event["participants"]
                or (source is None) != (event["organizer"] == self.owner)
                or (source is not None and source != ref)):
            raise PermissionError("invalid event or sync receipt")
        with plugin_boundary():
            async with asyncio.timeout(30):
                await self.provider.put(deepcopy(event), source)
                stored = await self.provider.get(event["id"])
        expected = dict(event, version=1, owner=self.owner)
        if stored != expected or type(stored["version"]) is not int:
            raise PermissionError("unverified calendar write")
        receipt = dict(event=expected, verified=True)
        if source is None:
            receipt["source_ref"] = ref
        return receipt
