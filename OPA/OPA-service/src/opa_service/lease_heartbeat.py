"""Maintain enabled registry leases for locally configured Gateway accounts."""

import asyncio
from base64 import urlsafe_b64encode
import logging
from pathlib import Path
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

log = logging.getLogger(__name__)


class LeaseHeartbeat:
    def __init__(self, issuer, client, credentials, accounts, *, public_key=None, readiness=None, interfaces=None):
        self.issuer = issuer.rstrip("/")
        self.client = client
        self.credentials = credentials
        self.accounts = accounts
        self.public_key = public_key
        self.readiness = readiness
        self.interfaces = interfaces
        self.tasks = {}

    def start(self):
        for account, local in self.accounts.items():
            if account not in self.tasks:
                identity = self.issuer, local["organization"], account
                self.tasks[account] = asyncio.create_task(self._run(identity, local))

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.tasks.clear()

    async def _run(self, identity, local):
        while True:
            await asyncio.sleep(30)
            try:
                await self.tick(identity, local)
            except Exception as exc:
                log.warning("OPA lease heartbeat failed for %s (%s)", identity[2], type(exc).__name__)

    async def tick(self, identity, local):
        record = await asyncio.to_thread(self.credentials.load, identity)
        lease = record and record["binding"]
        if not lease or not lease["heartbeat_enabled"] or lease.get("terminal"):
            return
        interfaces = self.interfaces(identity[2]) if self.interfaces else local["supported_interfaces"]
        if not interfaces or lease.get("interfaces") != interfaces or not lease.get("public_key"):
            return
        if self.public_key is None:
            public_key = await asyncio.to_thread(self.read_public_key, local["private_key_file"])
        else:
            public_key = await asyncio.to_thread(self.public_key, identity)
        if public_key != lease["public_key"]:
            return
        if self.interfaces is not None:
            ready = True  # The current connection supplied the matching interface above.
        elif self.readiness is None:
            ready = (await self.client.get(local["health_url"], follow_redirects=False)).is_success
        else:
            ready = await self.readiness(self.client, local["health_url"])
        if not ready:
            return
        # A new publication or account session may have arrived during the probe.
        current = await asyncio.to_thread(self.credentials.load, identity)
        if not current or current["binding"] != lease:
            return
        seq = lease.get("seq", 2)
        account = quote(identity[2], safe="")
        response = await self.client.put(
            f"{self.issuer}/opa/v1/leases/{account}/{lease['binding_version']}",
            headers={"Authorization": f"Bearer {lease['lease_token']}"},
            json={"seq": seq},
            follow_redirects=False,
        )
        if response.status_code == 204 or (
            response.status_code == 409 and response.json().get("errorCode") == "STALE_SEQUENCE"
        ):
            await asyncio.to_thread(self.credentials.advance_lease, identity, lease, seq + 1)
        elif response.status_code in (400, 401, 403, 404, 409):
            await asyncio.to_thread(self.credentials.advance_lease, identity, lease, None)
            log.warning("OPA registry stopped lease renewal for %s (HTTP %s)", identity[2], response.status_code)
        else:
            log.warning("OPA registry returned HTTP %s for %s", response.status_code, identity[2])

    @staticmethod
    def read_public_key(path):
        key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("OPA lease requires an Ed25519 key")
        der = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return urlsafe_b64encode(der).decode().rstrip("=")
