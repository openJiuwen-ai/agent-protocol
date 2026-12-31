"""Gateway login sessions and Profile discovery through OPA-center."""
import asyncio
from base64 import urlsafe_b64decode, urlsafe_b64encode
import re
import ssl
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_der_public_key

from ..directory import DirectoryUnavailable as CenterError
from .opa import WireCodec, profile_id
from .ports import Targets, permitted
from .protocol import epoch
from .registry import PATH, RegistrySession


def identity(address, organization):
    if not isinstance(address, str):
        raise ValueError("expected an Agent address")
    account, sep, rest = address.partition("/")
    name, at, domain = rest.partition("@")
    if (not sep or not at or not re.fullmatch(r"[a-z0-9.-]+", account) or account in (".", "..")
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name) or domain != organization):
        raise PermissionError("invalid or foreign Agent")
    return account, name


def exact_match(item, text):
    values = [item["username"], item["name"], item["displayName"], item["description"]]
    for skill in item["skills"]:
        values.extend([skill["id"], skill["name"], skill["description"]])
        values.extend(skill["tags"])
        values.extend(skill.get("examples", []))
    return any(text.casefold() == value.casefold() for value in values)


class ProfileDirectory:
    """One session per viewer. The host supplies the organization and trusted grants."""

    def __init__(self, session: RegistrySession, organization: str, *, codec=None):
        if not re.fullmatch(r"[a-z0-9.-]+", organization) or organization in (".", ".."):
            raise ValueError("invalid organization")
        self.session = session
        self.domain = organization
        self._profile_id = codec.remember if codec else profile_id

    async def _find(self, params):
        session = self.session
        if (not session.token or not session.agent or not session.route
                or session.expiry <= session.clock()):
            raise PermissionError("active binding required")
        query = {k: params[k] for k in ("limit", "cursor") if k in params}
        exact = params.get("exact_match")
        if exact:
            query["filter"] = dict(keyword=exact)
        if "intent" in params:
            query["text"] = params["intent"]
        if "agent_id" in params:
            account, name = identity(params["agent_id"], self.domain)
            query["filter"] = dict(username=account, agent=name)
        result = await session.rpc("Query", dict(resource="profile", **query))
        now = session.clock()
        if session.expiry <= now:
            raise PermissionError("binding expired during discovery")
        cards = []
        for item in result["items"]:
            if not item.get("enabled", True) or not item.get("visible", True):
                continue
            if exact and not exact_match(item, exact):
                continue
            if not item["route"] or epoch(item["expiresAt"]) <= now:
                continue
            address = f"{item['username']}/{item['agent']}@{self.domain}"
            if "agent_id" in params and address != params["agent_id"]:
                raise CenterError("directory returned another Agent")
            cards.append(dict(agent_id=address, profile_id=self._profile_id(item["name"]),
                              gateway_id=item["route"], relay_url=session.relay_url,
                              name=item["username"], display_name=item["displayName"],
                              description=item["description"], skills=item["skills"]))
        page = {"cards": cards}
        if "nextCursor" in result:
            page["next_cursor"] = result["nextCursor"]
        return page

    async def find(self, arguments: dict, *, targets: Targets | None) -> dict:
        """Return one visible page. None permits all targets and an empty tuple permits none."""
        if (not isinstance(arguments, dict) or arguments.keys() - {"exact_match", "intent", "limit", "cursor"}
                or not arguments.keys() & {"exact_match", "intent"}):
            raise ValueError("expected exact_match or intent and optional pagination")
        for field in ("exact_match", "intent", "cursor"):
            if field in arguments and (not isinstance(arguments[field], str) or not arguments[field].strip()):
                raise ValueError(f"invalid {field}")
        limit = arguments.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid page size")
        if targets is not None and not targets:
            return {"cards": []}
        query = dict(arguments, limit=limit)
        async for page in self._pages(query):
            matches = [c for c in page["cards"] if permitted(targets, c["agent_id"], c["profile_id"])]
            if matches or "next_cursor" not in page:
                return dict(page, cards=matches)

    async def resolve(self, agent_id: str, profile_id: str, *, targets: Targets | None) -> dict:
        """Re-read the exact selected Profile and its current route before delivery."""
        if not isinstance(profile_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", profile_id):
            raise ValueError("invalid Profile ID")
        if not permitted(targets, agent_id, profile_id):
            raise PermissionError("target not allowed")
        return await self._resolve(agent_id, profile_id)

    async def _resolve(self, agent_id, selected):
        async for page in self._pages({"agent_id": agent_id, "limit": 100}):
            for card in page["cards"]:
                if selected is None or card["profile_id"] == selected:
                    return card
        raise PermissionError("target unavailable")

    async def _pages(self, query):
        seen = {query.get("cursor")}
        while True:
            page = await self._find(query)
            cursor = page.get("next_cursor")
            if cursor and cursor in seen:
                raise CenterError("repeated directory cursor")
            yield page
            if not cursor:
                return
            seen.add(cursor)
            query = dict(query, cursor=cursor)


def checked_url(url, scheme):
    parsed = urlsplit(url)
    if (parsed.scheme != scheme or not parsed.hostname or parsed.username is not None
            or parsed.fragment or parsed.query or any(c.isspace() for c in url)):
        raise ValueError(f"invalid {scheme} endpoint")
    return url


def gateway_tls(*, ca, certificate=None, private_key=None):
    context = ssl.create_default_context(cafile=str(ca) if ca else None)
    if certificate or private_key:
        context.load_cert_chain(str(certificate), str(private_key))
    return context


class CenterClient:
    """Manage OPA-center sessions and connection-bound leases on one Gateway."""

    def __init__(self, *, endpoint, gateway_id, relay_url, agents, tls, timeout=10,
                 clock=time.time, allow_retired_history=False):
        self.endpoint = checked_url(endpoint, "https")
        if urlsplit(endpoint).path != PATH:
            raise ValueError("Expected the Registry RPC endpoint")
        self.relay_url = None if relay_url is None else checked_url(relay_url, "wss")
        if not gateway_id or not tls.check_hostname or tls.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("Gateway identity and verified TLS required")
        self.gateway_id = gateway_id
        self.accounts = {}
        for agent in agents:
            domain = agent.partition("@")[2]
            if not re.fullmatch(r"[a-z0-9.-]+", domain) or domain in (".", ".."):
                raise ValueError("invalid organization")
            account, _ = identity(agent, domain)
            if account in self.accounts or (self.accounts and domain != self.domain):
                raise ValueError("one Agent per account in a single organization required")
            self.accounts[account] = agent
            self.domain = domain
        if not self.accounts:
            raise ValueError("at least one local Agent required")
        self.tls, self.timeout, self.clock = tls, timeout, clock
        self.client = None
        self.allow_retired_history = allow_retired_history
        self.codec = WireCodec()
        self.route = None
        self.sessions = {}
        self._verified = set()
        self.locks = {agent: asyncio.Lock() for agent in self.accounts.values()}

    async def start(self):
        if self.client is None:
            self.client = httpx.AsyncClient(verify=self.tls, timeout=self.timeout,
                                            trust_env=False, follow_redirects=False)

    async def stop(self):
        client, self.client = self.client, None
        self.route = None
        self._verified.clear()

        await asyncio.gather(*(self.logout(agent) for agent in self.locks))
        if client:
            await client.aclose()

    async def logout(self, agent):
        """Serialize with renewal and forget local authority even if CloseSession fails."""
        async with self.locks[agent]:
            self._verified.discard(agent)
            binding = self.sessions.pop(agent, None)
            return await binding.close() if binding else True

    async def login(self, credentials, connection):
        if (not self.client or not isinstance(connection, str) or not connection.strip()
                or not isinstance(credentials, dict) or credentials.keys() != {"username", "password"}
                or not all(isinstance(value, str) and value for value in credentials.values())):
            raise PermissionError("invalid login")
        account = credentials["username"].lower()
        agent = self.accounts.get(account)
        if not agent:
            raise PermissionError("unconfigured account")
        async with self.locks[agent]:
            if not self.client:
                raise PermissionError("client stopped")
            key = Ed25519PrivateKey.generate()
            public = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
            session = RegistrySession(self.client, self.endpoint, self.relay_url, account, key,
                                      urlsafe_b64encode(public).decode().rstrip("="), self.clock)
            password = credentials["password"]
            name = await session.check_binding(password, previous=self.sessions.get(agent))
            if name != identity(agent, self.domain)[1]:
                raise PermissionError("configured Agent does not match this account")
            await session.login(password, name)
            previous = self.sessions.get(agent)
            self._verified.discard(agent)
            self.sessions[agent] = session
            if previous:
                await previous.close()
        return {"agent_id": agent, "owner": account + "@" + self.domain}

    def _session(self, agent):
        if not self.client or agent not in self.sessions:
            raise PermissionError("binding login required")
        return self.sessions[agent]

    def attach(self, agent, connection):
        if not isinstance(connection, str) or not connection.strip():
            raise PermissionError("connection required")
        binding = self._session(agent)
        if binding.connection != connection:
            self._verified.discard(agent)
            binding.connection = connection

    def detach(self, agent, connection):
        binding = self.sessions.get(agent)
        if binding and binding.connection == connection:
            binding.connection = None
            self._verified.discard(agent)

    def requires_login(self, agent):
        binding = self.sessions.get(agent)
        return binding is None or binding.expired

    def is_active(self, agent, connection):
        binding = self.sessions.get(agent)
        return (agent in self._verified and binding is not None and binding.connection == connection
                and not binding.expired and binding.route == self.route and binding.expiry > self.clock())

    async def heartbeat(self, agent, connection):
        """Publish or renew only for the current authenticated business connection."""
        binding = self._session(agent)
        async with self.locks[agent]:
            route = self.route
            if (not connection or not route or self.sessions.get(agent) is not binding
                    or binding.connection != connection):
                return
            if binding.expired:
                self._verified.discard(agent)
                binding.expiry = 0
                return
            version = binding.version
            try:
                await binding.heartbeat(route)
                if agent not in self._verified or version != binding.version:
                    self._verified.discard(agent)
                    await self._check_publication(binding, route)
            except BaseException:
                self._verified.discard(agent)
                raise
            # The WebSocket or the host connection may have changed during the RPC.
            if self.client and self.route == route and binding.connection == connection:
                self._verified.add(agent)

    async def _check_publication(self, binding, route):
        await binding.current_user()
        query = dict(resource="agent", filter=dict(username=binding.account, name=binding.agent))
        page = await binding.rpc("Query", query)
        if len(page["items"]) != 1 or "nextCursor" in page:
            raise PermissionError("expected one active local Agent")
        row = page["items"][0]
        if (row["username"] != binding.account or row["name"] != binding.agent
                or row["route"] != route or epoch(row["expiresAt"]) <= self.clock()
                or row["bindingVersion"] != binding.version
                or row["keys"] != [dict(kid=binding.kid, publicKey=binding.public_key)]):
            raise PermissionError("published identity does not match this Gateway")

    def identity(self, address):
        return identity(address, self.domain)

    def account(self, agent):
        account, _ = self.identity(agent)
        if self.accounts.get(account) != agent:
            raise PermissionError("unconfigured local Agent")
        return account

    def address(self, name):
        if name in self.accounts:
            return self.accounts[name]
        # Remote grants must specify the actual Agent, not just its owner.
        self.identity(name)
        return name

    def signing_identity(self, agent, connection=None):
        """Resolve the current lease at the point of use. Never cache a signing identity."""
        binding = self._session(agent)
        if not self.is_active(agent, binding.connection if connection is None else connection):
            raise PermissionError("inactive binding")
        return binding.kid, binding.key

    @property
    def keys(self):
        """Snapshot for host readiness checks. Only active Agents have signing keys."""
        keys = dict.fromkeys(self.accounts.values())
        for agent, binding in self.sessions.items():
            if self.is_active(agent, binding.connection):
                keys[agent] = binding.kid, binding.key
        return keys

    def _active(self, agent):
        binding = self._session(agent)
        if not self.is_active(agent, binding.connection):
            raise PermissionError("inactive binding")
        return binding

    def _check_current(self, agent, session, connection):
        if self.sessions.get(agent) is not session or not self.is_active(agent, connection):
            raise PermissionError("superseded binding")

    async def _query(self, sender, **params):
        session = self._active(sender)
        connection = session.connection
        result = await session.rpc("Query", params)
        self._check_current(sender, session, connection)
        return result

    def _route(self, item, name):
        if not item["route"] or epoch(item["expiresAt"]) <= self.clock():
            raise PermissionError("expired or unavailable route")
        agent = f"{item['username']}/{name}@{self.domain}"
        self.identity(agent)
        return dict(agent_id=agent, gateway_id=item["route"], relay_url=self.relay_url)

    async def find(self, sender, arguments, targets):
        session = self._active(sender)
        connection = session.connection
        directory = ProfileDirectory(session, self.domain, codec=self.codec)
        page = await directory.find(arguments, targets=targets)
        self._check_current(sender, session, connection)
        return page

    async def resolve(self, sender, target, refresh, profile_id=None):
        """Always refresh the selected Profile. Agent-only lookups support existing peers."""
        self.identity(target)
        session = self._active(sender)
        connection = session.connection
        directory = ProfileDirectory(session, self.domain, codec=self.codec)
        if profile_id is None:
            card = await directory._resolve(target, None)
        else:
            card = await directory.resolve(target, profile_id, targets=None)
        self._check_current(sender, session, connection)
        return card

    async def live_row(self, viewer, name, card=None, *, own=False, public=False):
        """Resolve one party by its original card or Agent, never by a replacement."""
        query = dict(resource="agent", filter=dict(name=name))
        if card is not None:
            query = dict(resource="profile", filter=dict(name=card, agent=name))
        elif public:
            query = dict(resource="profile", filter=dict(agent=name), limit=100)
        seen = set()
        while True:
            result = await self._query(viewer, **query)
            rows = result["items"]
            if card is not None or not public:
                if len(rows) != 1 or "nextCursor" in result:
                    raise PermissionError("ambiguous or unavailable party")
            for row in rows:
                if (row.get("agent", row["name"]) != name or (card is not None and row["name"] != card)
                        or not row.get("enabled", True) or not row.get("visible", True)
                        or (own and "agent" in row and row.get("visible") is not True)):
                    continue
                route = self._route(row, name)
                keys = row["keys"]
                if (len({k["kid"] for k in keys}) != len(keys)
                        or len({k["publicKey"] for k in keys}) != len(keys)):
                    raise PermissionError("ambiguous signing keys")
                if own:
                    binding = self._session(viewer)
                    self.signing_identity(viewer)
                    if (route["agent_id"] != viewer or row["route"] != binding.route
                            or row["bindingVersion"] != binding.version
                            or dict(kid=binding.kid, publicKey=binding.public_key) not in keys):
                        raise PermissionError("local binding superseded")
                return row
            cursor = result.get("nextCursor")
            if not cursor or cursor in seen:
                raise PermissionError("no matching public profile")
            seen.add(cursor)
            query["cursor"] = cursor

    async def agent_row(self, sender, target):
        account, name = self.identity(target)
        result = await self._query(sender, resource="agent", filter=dict(username=account, name=name))
        rows = result["items"]
        if (len(rows) != 1 or "nextCursor" in result or rows[0]["username"] != account
                or rows[0]["name"] != name):
            raise PermissionError("route target changed or unavailable")
        self._route(rows[0], name)
        return rows[0]

    async def resolve_route(self, sender, target, conversation_id):
        if not conversation_id:
            raise PermissionError("existing conversation required")
        item = await self.agent_row(sender, target)
        return self._route(item, item["name"])

    async def public_key(self, agent, kid, *, requester, historical=False):
        account, name = self.identity(agent)
        page = await self._query(requester, resource="publicKey", filter=dict(agent=name, kid=kid))
        if len(page["items"]) != 1 or "nextCursor" in page:
            raise PermissionError("missing key")
        result = page["items"][0]
        allowed = {"active"}
        if historical and self.allow_retired_history:
            allowed.add("retired")
        if (result["agent"] != name or result["username"] != account
                or result["kid"] != kid or result["status"] not in allowed):
            raise PermissionError("untrusted signing key")
        key = load_der_public_key(urlsafe_b64decode(result["publicKey"] + "="))
        if not isinstance(key, Ed25519PublicKey):
            raise PermissionError("invalid signing key")
        return key
