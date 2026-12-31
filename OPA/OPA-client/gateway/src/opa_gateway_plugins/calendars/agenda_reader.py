"""Read the local agenda database for legacy Workbench requests."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
import sqlite3

from opa_service.secretary_permissions import read_object

_ZONE = timezone(timedelta(hours=8))
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TICK = timedelta(microseconds=1)


def calendar_month(directory, owner, month, *, plugin=False):
    """Read the same agenda.py SQLite calendar, including events spanning midnight."""
    if not isinstance(month, str) or not re.fullmatch(r"[1-9]\d{3}-(0[1-9]|1[012])", month):
        raise ValueError("Invalid month")
    binding = read_object(directory / ".opa-calendar.json")
    # Existing plugin calendars also accept an owner-only config.
    if binding.get("owner") != owner or binding.get("home", ".agenda" if plugin else None) != ".agenda":
        raise ValueError("Calendar ownership mismatch")
    path = directory / ".agenda" / (sha256(owner.encode()).hexdigest() + ".sqlite3")
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        raise ValueError("Uninitialized calendar")
    first = datetime.fromisoformat(month + "-01T00:00:00+08:00")
    following = (first + timedelta(days=32)).replace(day=1)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        rows = db.execute("""SELECT id,title,start,end,organizer,participants FROM events
            WHERE start < ? AND end > ? AND NOT EXISTS
            (SELECT 1 FROM superseded s WHERE s.id=events.id AND s.version=events.version)
            ORDER BY start,end,id""", ((following - _EPOCH) // _TICK, (first - _EPOCH) // _TICK))
        return [dict(id=key, title=title, organizer=host, participants=json.loads(people),
                     start=(_EPOCH + start * _TICK).astimezone(_ZONE).isoformat(),
                     end=(_EPOCH + end * _TICK).astimezone(_ZONE).isoformat())
                for key, title, start, end, host, people in rows]
