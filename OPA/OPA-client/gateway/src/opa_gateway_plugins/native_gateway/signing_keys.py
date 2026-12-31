"""Gateway-owned, profile-local OPA signing keys."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import closing
import sqlite3
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

from agent_gateway.auth.session_store import decrypt_json, encrypt_json


class RebindRequired(ValueError):
    """An explicit rebind is required before replacing registry state."""


class SigningKeys:
    def __init__(self, path):
        self.path = path

    def _connect(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return sqlite3.connect(self.path)

    def load(self, identity, *, create=False):
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS signing_keys (
                issuer TEXT, organization TEXT, account TEXT, encrypted TEXT NOT NULL,
                PRIMARY KEY (issuer, organization, account))""")
            if create:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT encrypted FROM signing_keys WHERE issuer=? AND organization=? AND account=?", identity,
            ).fetchone()
            if row:
                return Ed25519PrivateKey.from_private_bytes(urlsafe_b64decode(decrypt_json(row[0])))
            if not create:
                raise KeyError("No managed OPA signing key")
            key = Ed25519PrivateKey.generate()
            raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
            db.execute("INSERT INTO signing_keys VALUES (?, ?, ?, ?)",
                       (*identity, encrypt_json(urlsafe_b64encode(raw).decode("ascii"))))
            return key

    def public_key(self, identity, *, create=False):
        return self.encode_public_key(self.load(identity, create=create))

    @staticmethod
    def encode_public_key(key):
        der = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        return urlsafe_b64encode(der).decode("ascii").rstrip("=")

    def sign(self, identity, message, *, credentials=None):
        try:
            key = self.load(identity)
            if credentials is not None:
                record = credentials.load(identity)
                lease = record and record["binding"]
                if (not lease or lease.get("terminal")
                        or lease.get("public_key") != self.encode_public_key(key)):
                    raise ValueError("Managed OPA signing key has no matching binding")
            return key.sign(message)
        except sqlite3.Error as exc:
            raise ValueError("OPA signing key store unavailable") from exc

    def publication_id(self, identity, token_hash, parameters, *, replace):
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS signing_publications (
                issuer TEXT, organization TEXT, account TEXT, encrypted TEXT NOT NULL,
                PRIMARY KEY (issuer, organization, account))""")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT encrypted FROM signing_publications WHERE issuer=? AND organization=? AND account=?",
                identity,
            ).fetchone()
            if row:
                previous = decrypt_json(row[0])
                if previous["session"] == token_hash:
                    if previous["parameters"] != parameters:
                        raise ValueError("OPA publication parameters changed during a binding session")
                    return previous["id"]
                if not replace:
                    raise RebindRequired("Explicit OPA rebind required after a previous publication attempt")
            operation = uuid4().hex
            record = {"id": operation, "session": token_hash, "parameters": parameters}
            db.execute("INSERT OR REPLACE INTO signing_publications VALUES (?, ?, ?, ?)",
                       (*identity, encrypt_json(record)))
            return operation
