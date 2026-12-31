"""Encrypted local registry credentials, scoped to a registry and account."""

from contextlib import closing
from pathlib import Path
import sqlite3
import time



class RegistryCredentials:
    def __init__(self, path: Path, *, encrypt, decrypt):
        self.path = Path(path)
        self.encrypt = encrypt
        self.decrypt = decrypt

    def _connect(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        try:
            db.execute(
                """CREATE TABLE IF NOT EXISTS credentials (
                    issuer TEXT NOT NULL, organization TEXT NOT NULL, account TEXT NOT NULL,
                    encrypted TEXT NOT NULL, PRIMARY KEY (issuer, organization, account)
                )"""
            )
        except BaseException:
            db.close()
            raise
        return db

    def _read(self, db, identity):
        row = db.execute(
            "SELECT encrypted FROM credentials WHERE issuer=? AND organization=? AND account=?",
            identity,
        ).fetchone()
        return self.decrypt(row[0]) if row else None

    def save_access(self, identity, token, *, expires_at, issued_at, member_instance):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._read(db, identity)
            if current and current["issued_at"] > issued_at:
                raise ValueError("An updated registry access token is already stored")
            binding = None
            if current and current["member_instance"] == member_instance:
                binding = current["binding"]
            self._write(db, identity, {
                "access_token": token, "expires_at": expires_at, "issued_at": issued_at,
                "member_instance": member_instance, "binding": binding,
            })

    def save_lease(self, identity, access_token, *, lease_token, binding_version, heartbeat_enabled, interfaces=None, public_key=None):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._read(db, identity)
            if (not current or current["access_token"] != access_token
                    or current["expires_at"] <= time.time()):
                raise ValueError("Registry access token has expired or changed")
            binding = current["binding"]
            if binding and binding["binding_version"] > binding_version:
                raise ValueError("An updated registry binding is already stored")
            same_lease = (binding and binding["binding_version"] == binding_version
                          and binding["lease_token"] == lease_token)
            current["binding"] = {
                "lease_token": lease_token, "binding_version": binding_version,
                "heartbeat_enabled": heartbeat_enabled,
                "interfaces": interfaces, "public_key": public_key,
                "seq": binding.get("seq", 2) if same_lease else 2,
                "terminal": binding.get("terminal", False) if same_lease else False,
            }
            self._write(db, identity, current)

    def advance_lease(self, identity, expected, next_seq):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._read(db, identity)
            if current and current["binding"] == expected:
                if next_seq is None:
                    current["binding"]["terminal"] = True
                else:
                    current["binding"]["seq"] = next_seq
                self._write(db, identity, current)

    def load(self, identity):
        with closing(self._connect()) as db:
            return self._read(db, identity)

    def _write(self, db, identity, record):
        db.execute(
            """INSERT INTO credentials (issuer, organization, account, encrypted) VALUES (?, ?, ?, ?)
               ON CONFLICT (issuer, organization, account) DO UPDATE SET encrypted=excluded.encrypted""",
            (*identity, self.encrypt(record)),
        )
