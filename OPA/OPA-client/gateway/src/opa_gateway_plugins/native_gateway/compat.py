"""OPA over the existing ARD directory and signed Nginx relay-rpc channel."""
import asyncio
import hashlib
import json
from base64 import urlsafe_b64decode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key
from opa_service.communication.errors import OPAError, RPCError, Undelivered

from opa_service.relay import RelayRoute, binding_address
from opa_service.core.ports import ConversationClosed, NotDelivered, permitted
from opa_service.core.protocol import owner, validate


class ManagedKey:
    def __init__(self, messaging, account):
        self.messaging, self.account = messaging, account

    def sign(self, data):
        return self.messaging.signer(self.account, data)


class DirectoryAdapter:
    def __init__(self, messaging, organization):
        self.messaging = messaging
        self.organization = organization
        self.relay = messaging.transport.relay
        if self.relay is None or not messaging.signer:
            raise ValueError("Collaboration mode requires managed signing and Nginx Relay")

    def address(self, account):
        agent = f"{account}/jiuwen@{self.organization}"
        validate("AgentAddress", agent)
        owner(agent)
        return agent

    def account(self, agent):
        account = agent.split("/")[0]
        if self.address(account) != agent:
            raise PermissionError("unexpected organization or Agent")
        return account

    async def login(self, credentials, connection):
        raise PermissionError("use the existing Gateway authentication and opa.session.bind")

    async def heartbeat(self, agent, connection):
        # ManagedBinding and LeaseHeartbeat remain the only publishers.
        return None

    def _card(self, account, entry):
        if (not entry or entry.get("identifier") != f"urn:air:{self.organization}:agent/{account}/jiuwen"
                or entry["data"]["name"] != account):
            raise PermissionError("unknown Agent")
        return entry["data"]

    async def resolve(self, sender, target, refresh, profile_id=None):
        account = self.account(target)
        entry = await self.messaging.directory.find_account(account)
        return self._resolve_entry(target, account, entry, profile_id)

    def _resolve_entry(self, target, account, entry, profile_id):
        data = self._card(account, entry)
        tenant = binding_address(entry, self.relay.url)
        if not tenant or tenant.split("/")[1:2] != [account]:
            raise PermissionError("Agent offline")
        # This legacy directory exposes only explicitly provisioned profiles.
        profiles = data.get("profiles", [])
        if not isinstance(profiles, list) or (profile_id is not None and profile_id not in profiles):
            raise PermissionError("profile unavailable")
        return dict(agent_id=target, profile_id=profile_id, name=account, description=data.get("description", ""),
                    gateway_id=tenant, relay_url=self.relay.url)

    async def resolve_route(self, sender, target, conversation_id):
        return await self.resolve(sender, target, True)

    async def find(self, sender, arguments, targets):
        validate("FindToolParams", arguments)
        limit = arguments.get("limit", 5)
        exact = arguments.get("exact_match")
        if exact:
            candidates = [exact.lower()]
        else:
            hits = await self.messaging.directory.search(arguments["intent"], 100)
            candidates = [hit["displayName"] for hit in hits]
        cards = []
        for account in candidates:
            try:
                target = self.address(account)
                entry = await self.messaging.directory.find_account(account)
                profiles = self._card(account, entry).get("profiles", [])
                if not isinstance(profiles, list):
                    raise PermissionError("invalid profile list")
                for profile in profiles:
                    validate("ProfileId", profile)
                    if permitted(targets, target, profile):
                        cards.append(self._resolve_entry(target, account, entry, profile))
            except PermissionError:
                continue
        # ARD has no cursor. Recompute visibility on every page and reject stale offsets.
        criteria = {k: v for k, v in arguments.items() if k != "cursor"}
        digest = hashlib.sha256(json.dumps([sender, criteria, cards], sort_keys=True).encode()).hexdigest()
        offset = 0
        if "cursor" in arguments:
            prefix, _, index = arguments["cursor"].partition(".")
            if prefix != digest or not index.isdecimal() or not 0 < int(index) < len(cards):
                raise ValueError("invalid directory cursor")
            offset = int(index)
        result = dict(cards=cards[offset:offset + limit])
        if offset + limit < len(cards):
            result["next_cursor"] = f"{digest}.{offset + limit}"
        return result

    async def public_key(self, agent, kid, *, requester, historical=False):
        account = self.account(agent)
        if kid != account:
            raise PermissionError("unexpected current signing key")
        data = self._card(account, await self.messaging.directory.find_account(account))
        extensions = data.get("capabilities", {}).get("extensions", [])
        encoded = next((e["params"]["messagePublicKey"] for e in extensions
                        if e.get("params", {}).get("messagePublicKey")), None)
        if not encoded:
            raise PermissionError("no registered public key")
        key = load_der_public_key(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        if not isinstance(key, Ed25519PublicKey):
            raise PermissionError("invalid registered signing key")
        return key


class NginxAdapter:
    """Multiplex collaboration calls on the existing authenticated relay connection."""

    def __init__(self, directory):
        self.directory = directory
        self.relay = directory.relay
        self.relay_url = self.relay.url

    @property
    def ready(self):
        return bool(self.relay.connection_route)

    async def start(self, receive, page):
        self.receive, self.page = receive, page
        self.relay.collaboration_handler = self._incoming
        await self.directory.messaging.transport.start()

    async def stop(self):
        await self.directory.messaging.transport.close()
        self.relay.collaboration_handler = None

    async def _incoming(self, sender, recipient, source, method, params):
        origin, target = self.directory.address(sender), self.directory.address(recipient)
        if method == "opa.task.sync":
            if params["auth"]["agent"] != origin:
                raise PermissionError("sync signer mismatch")
            return await self.page(params, source_gateway=source, expected_recipient=target)
        msg = params["message"]
        if method == "opa.event":
            if (msg["kind"] in ("request", "close") or params.get("type") != "message"
                    or params.get("peer_seq") != msg["seq"]):
                raise ValueError("invalid event")
        elif method != "opa.send" or msg["kind"] not in ("request", "close"):
            raise ValueError("invalid message method")
        if msg["from"]["agent"] != origin or msg["to"] != target:
            raise PermissionError("relay participants mismatch")
        return await self.receive(msg, source_gateway=source) or {}

    async def _call(self, sender, recipient, method, params):
        # A recovered secretary may commit its answer before WSS finishes reconnecting.
        # _request_peer waits for readiness within the bounded timeout below.
        if not self.ready and method != "opa.event":
            raise NotDelivered("Relay disconnected")
        route = RelayRoute(self.directory.messaging.relay_node(recipient), recipient, sender)
        try:
            async with asyncio.timeout(10):
                return await self.relay._request_peer(route=route, method=method, params=params, timeout_s=10)
        except Undelivered as exc:
            if not exc.outcome_unknown and exc.reason == "unreachable":
                raise NotDelivered("no route") from exc
            raise ConnectionError("Relay outcome unknown") from exc
        except RPCError as exc:
            if exc.data == dict(reason="conversation_closed", retryable=False):
                raise ConversationClosed("conversation_closed") from exc
            raise ConnectionError("Relay RPC failed") from exc
        except OPAError as exc:
            raise ConnectionError("Relay RPC failed") from exc

    async def send(self, card, message):
        sender = self.directory.account(message["from"]["agent"])
        recipient = self.directory.account(message["to"])
        if message["kind"] in ("request", "close"):
            return await self._call(sender, recipient, "opa.send", {"message": message})
        return await self._call(sender, recipient, "opa.event", dict(
            type="message", peer_seq=message["seq"], message=message))

    async def sync(self, card, query):
        sender = self.directory.account(query["auth"]["agent"])
        recipient = self.directory.account(card["agent_id"])
        return await self._call(sender, recipient, "opa.task.sync", query)
