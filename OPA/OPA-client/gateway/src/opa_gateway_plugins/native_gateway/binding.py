"""Publish a Gateway-managed signing key for an authenticated OPA account."""

import asyncio
from hashlib import sha256
import logging
import time
from urllib.parse import urlsplit

from opa_service.relay import BINDING
from .signing_keys import RebindRequired


async def binding_ready(client, url):
    endpoint = urlsplit(url)
    if endpoint.scheme == "tcp":
        try:
            async with asyncio.timeout(3):
                _, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port)
                writer.close()
                await writer.wait_closed()
            return True
        except (OSError, TimeoutError):
            return False
    return (await client.get(url, follow_redirects=False)).is_success


class ManagedBinding:
    def __init__(self, issuer, client, directory, keys, credentials, accounts):
        self.issuer = issuer
        self.client = client
        self.directory = directory
        self.keys = keys
        self.credentials = credentials
        self.accounts = accounts
        self.relay = None
        self.locks = {account: asyncio.Lock() for account in accounts}
        for account in accounts.values():
            if "health_url" not in account:
                continue
            health_url = urlsplit(account["health_url"])
            if (health_url.scheme not in {"http", "https", "tcp"}
                    or health_url.hostname not in {"127.0.0.1", "::1", "localhost"}
                    or health_url.username is not None or (health_url.scheme == "tcp" and not health_url.port)):
                raise ValueError("Managed OPA binding health check must use a loopback URL")

    def interfaces(self, account):
        if self.relay is None:
            return self.accounts[account]["supported_interfaces"]
        if self.relay.connection_route is None:
            return None
        return [{"url": self.relay.url, "tenant": self.relay.tenant(account),
                 "protocolBinding": BINDING, "protocolVersion": "1.0"}]

    async def refresh_relay(self):
        while True:
            for account, local in self.accounts.items():
                identity = self.issuer, local["organization"], account
                try:
                    async with self.locks[account]:
                        record = await asyncio.to_thread(self.credentials.load, identity)
                        lease = record and record["binding"]
                        if (not lease or lease.get("terminal") or record["expires_at"] <= time.time()
                                or lease.get("interfaces") == self.interfaces(account)
                                or not any(item.get("protocolBinding") == BINDING
                                           for item in lease.get("interfaces") or ())):
                            continue
                        await self._publish(identity, record["access_token"], replace=True)
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "OPA Relay binding refresh failed for %s (%s)", account, type(exc).__name__)
            await asyncio.sleep(10)

    async def publish(self, identity, token, *, replace):
        if identity[2] not in self.locks:
            raise ValueError("OPA binding account is not configured for this Gateway")
        if self.relay is not None:
            await self.relay.wait_ready()
        async with self.locks[identity[2]]:
            return await self._publish(identity, token, replace=replace)

    async def _publish(self, identity, token, *, replace):
        account = self.accounts.get(identity[2])
        if account is None or identity[:2] != (self.issuer, account["organization"]):
            raise ValueError("OPA binding account is not configured for this Gateway")
        interfaces = self.interfaces(identity[2])
        if not interfaces or (self.relay is None and not await binding_ready(self.client, account["health_url"])):
            raise ValueError("Local OPA binding health check failed")

        card = await self.directory.find_account(identity[2])
        data = (card or {}).get("data", {})
        public_keys = {
            params["messagePublicKey"]
            for extension in data.get("capabilities", {}).get("extensions", ())
            if (params := extension.get("params", {})).get("messagePublicKey")
        }
        public_key = await asyncio.to_thread(self.keys.public_key, identity, create=True)
        record = await asyncio.to_thread(self.credentials.load, identity)
        lease = record and record["binding"]
        if (public_keys == {public_key} and data.get("supportedInterfaces") == interfaces
                and lease and lease.get("public_key") == public_key
                and lease.get("interfaces") == interfaces and not lease.get("terminal")):
            return lease["binding_version"]

        # An offline directory card no longer exposes the previous signing key.
        if card and (public_keys != {public_key} or data.get("supportedInterfaces") != interfaces) and not replace:
            raise RebindRequired("The published OPA binding differs or cannot be verified")

        body = {"supportedInterfaces": interfaces, "messagePublicKey": public_key, "issueLeaseToken": True}
        operation = await asyncio.to_thread(
            self.keys.publication_id, identity, sha256(token.encode()).hexdigest(), body, replace=replace,
        )
        response = await self.client.post(
            f"{self.issuer}/opa/v1/me/bindings",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": operation},
            json=body, follow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
        lease_token = result["leaseToken"]
        version = result["bindingVersion"]
        heartbeat = result["heartbeatEnabled"]
        if not isinstance(lease_token, str) or not lease_token or type(version) is not int or version < 1 or type(heartbeat) is not bool:
            raise ValueError("Invalid OPA registry lease response")
        await asyncio.to_thread(
            self.credentials.save_lease, identity, token, lease_token=lease_token, binding_version=version,
            heartbeat_enabled=heartbeat, interfaces=interfaces, public_key=public_key,
        )
        return version
