"""Map Registry profile rows to legacy tool cards."""
import asyncio
import logging

from .protocol import epoch
from .registry import RegistrySession
from ..directory import DirectoryUnavailable
from ..relay import BINDING, ROUTE, binding_address


log = logging.getLogger(__name__)


class RegistryDirectory(RegistrySession):
    """Expose one unambiguous online profile per account to legacy tools."""

    async def start(self, relay, password, *, replace=False):
        await relay.wait_ready()
        agent = await self.check_binding(password, replace=replace)
        await self.login(password, agent)
        try:
            await self.heartbeat(relay.connection_route)
            card = await self.find_account(self.account)
            if (not card or binding_address(card, self.relay_url) != relay.tenant(self.account)
                    or card["identifier"] != self.agent
                    or card["data"]["capabilities"]["extensions"][0]["params"]["messagePublicKey"] != self.public_key):
                raise DirectoryUnavailable("Published profile does not match this Gateway")
            self.worker = asyncio.create_task(self.renew(relay))
        except BaseException:
            await self.close()
            raise

    async def renew(self, relay):
        while True:
            await asyncio.sleep(1)
            if not relay.connection_route:
                continue
            if self.route == relay.connection_route and self.clock() < self.next_renewal:
                continue
            try:
                await self.heartbeat(relay.connection_route)
            except Exception as exc:
                log.warning("Registry renewal failed (%s)", type(exc).__name__)
                await asyncio.sleep(4)

    def card(self, item):
        name, route, keys = item["username"], item["route"], item.get("keys", [])
        if (not item.get("enabled", True) or not item.get("visible", True)
                or not route or not ROUTE.fullmatch(route) or len(keys) != 1
                or epoch(item["expiresAt"]) <= self.clock()):
            raise DirectoryUnavailable("Expected a live profile with one signing key")
        interface = dict(url=self.relay_url, tenant=f"{route}/{name}/gateway-{name}",
                         protocolBinding=BINDING, protocolVersion="1.0")
        return {"identifier": item["agent"], "displayName": name, "data": {
            "name": name, "description": item.get("description", ""), "skills": item.get("skills", []),
            "supportedInterfaces": [interface],
            "capabilities": {"extensions": [{"params": {"messagePublicKey": keys[0]["publicKey"]}}]}}}

    async def find_account(self, account):
        result = await self.rpc("Query", dict(resource="profile", filter={"username": account}, limit=2))
        items = result["items"]
        if not items:
            return None
        if len(items) != 1 or "nextCursor" in result or items[0]["username"] != account:
            raise DirectoryUnavailable("Expected one matching profile")
        return self.card(items[0])

    async def search(self, query, limit):
        result = await self.rpc("Query", dict(resource="profile", text=query, limit=limit))
        return [{"identifier": item["agent"], "displayName": item["username"], "agent": self.card(item)}
                for item in result["items"]]
