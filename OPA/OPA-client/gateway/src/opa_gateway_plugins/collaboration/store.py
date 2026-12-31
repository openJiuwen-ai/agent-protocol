"""Local host locators only. The service owns messages, business states and delivery."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


def client_state_dir(directory):
    """Keep an existing instance's host database and Work directories together."""
    root = Path(directory)
    current = root / "opa-client"
    if current.is_symlink():
        raise ValueError("unsafe OPA Client state directory")
    # A versioned host database could hold unrelated identities or pending calls.
    # Do not initialize a second database next to it or migrate it automatically.
    if not (current / "host.sqlite3").is_file() and any(root.glob("opa-client-*/host.sqlite3")):
        raise ValueError("existing Client state requires a fresh state_directory")
    return current


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions(
                    key TEXT PRIMARY KEY, identity TEXT NOT NULL, sid TEXT UNIQUE NOT NULL,
                    project TEXT NOT NULL, deadline REAL NOT NULL, state TEXT NOT NULL, ref TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS turns(
                    sid TEXT, turn TEXT, message TEXT, fingerprint TEXT, state TEXT,
                    PRIMARY KEY(sid,turn), UNIQUE(sid,message));
                CREATE TABLE IF NOT EXISTS calls(
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, interrupt TEXT,
                    state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS owners(sid TEXT PRIMARY KEY, identity TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS owner_principals(sid TEXT PRIMARY KEY, principal TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS ended_sessions(
                    sid TEXT PRIMARY KEY, principal TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
                    attempted REAL NOT NULL DEFAULT 0);
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.root / "host.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def one(self, sql, *args):
        with self.transaction() as db:
            return db.execute(sql, args).fetchone()

    def is_secretary(self, sid):
        return bool(self.one("SELECT 1 FROM sessions WHERE sid=?", sid))

    def owner(self, sid, identity):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM sessions WHERE sid=?", (sid,)).fetchone():
                raise PermissionError("secretary cannot act as owner")
            db.execute("INSERT OR IGNORE INTO owners VALUES (?,?)", (sid, identity))
            if db.execute("SELECT identity FROM owners WHERE sid=?", (sid,)).fetchone()[0] != identity:
                raise PermissionError("owner principal changed")

    def reserve(self, call_id, fingerprint, interrupt):
        with self.transaction() as db:
            old = db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
            if old:
                if old["fingerprint"] != fingerprint:
                    raise ValueError("call_conflict")
                raise PermissionError("duplicate or unresolved call")
            db.execute("INSERT INTO calls VALUES (?,?,?,?)", (call_id, fingerprint, interrupt, "running"))

    def mark(self, call_id, state):
        with self.transaction() as db:
            db.execute("UPDATE calls SET state=? WHERE id=?", (state, call_id))
