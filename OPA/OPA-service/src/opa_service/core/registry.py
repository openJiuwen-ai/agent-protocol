"""One business session on the deployed organization registry."""
import asyncio
from base64 import urlsafe_b64encode
import hashlib
import logging
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import rfc8785
from jsonschema import ValidationError

from ..directory import DirectoryUnavailable
from ..relay import ROUTE
from .opa import CONTROL_PREFIX
from .protocol import epoch, validate

log = logging.getLogger(__name__)
PATH = "/opa/v1/center"


class RegistrySession:
    def __init__(self, client, url, relay_url, account, key, public_key, clock=time.time):
        self.client = client
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or parsed.path.rstrip("/") not in ("", PATH)):
            raise ValueError("Expected an HTTPS organization center")
        self.endpoint = parsed._replace(path=PATH).geturl()
        self.relay_url, self.account = relay_url, account
        self.key, self.public_key, self.clock = key, public_key, clock
        self.token = self.kid = self.agent = self.route = self.worker = None
        self.seq = self.expiry = self.next_renewal = self.version = 0
        self.pending = self.connection = None
        self.session_end = None
        self.login_required = False
        self.expected_user_revision = None

    @property
    def expired(self):
        return self.login_required or (self.session_end is not None and self.clock() >= self.session_end)

    async def rpc(self, method, params, *, cookies=None):
        request_id = uuid4().hex
        token = self.token
        if cookies is not None and token:
            raise ValueError("Management and binding sessions must be separate")
        headers = {"Authorization": "Bearer " + token} if token else {}
        try:
            validate("Registry" + method + "Params", params)
            # Bypass shared cookies and prohibit redirects, including at login.
            request = httpx.Request("POST", self.endpoint, headers=headers,
                                    json=dict(jsonrpc="2.0", method=method, params=params, id=request_id))
            if cookies is not None:
                cookies.set_cookie_header(request)
            response = await self.client.send(request, follow_redirects=False)
            if response.status_code != 200:
                raise DirectoryUnavailable(f"{method} HTTP {response.status_code}")
            row = response.json()
            if (token and self.token == token and isinstance(row, dict)
                    and row.get("jsonrpc") == "2.0" and row.get("id") == request_id
                    and "result" not in row and isinstance(row.get("error"), dict)):
                data = row["error"].get("data")
                code = data.get("errorCode") if isinstance(data, dict) else None
                if code == "UNAUTHENTICATED":
                    self.login_required = True
                    self.expiry = 0
                    raise DirectoryUnavailable("OPA login required")
                if method == "ReportHeartbeat" and code == "LEASE_EXPIRED":
                    # Only a definitive rejection permits changing the signed retry.
                    self.pending = None
                    self.expiry = 0
                    raise DirectoryUnavailable("OPA lease expired")
            if (not isinstance(row, dict) or set(row) != {"jsonrpc", "id", "result"}
                    or row["jsonrpc"] != "2.0" or row["id"] != request_id or self.token != token):
                raise DirectoryUnavailable(f"{method} rejected or uncorrelated")
            result = row["result"]
            validate("Registry" + method + "Result", result)
            if cookies is not None:
                cookies.extract_cookies(response)
            if method == "Query":
                schema = {"agent": "Agent", "profile": "Profile", "publicKey": "HistoricalKey",
                          "user": "User"}[params["resource"]]
                for item in result["items"]:
                    validate("Registry" + schema, item)
            return result
        except (httpx.HTTPError, ValueError, ValidationError):
            raise DirectoryUnavailable(f"{method} failed") from None

    async def check_binding(self, password, *, replace=False, previous=None):
        # Only a management session can distinguish offline Agents from hidden ones.
        cookies = httpx.Cookies()
        login = dict(username=self.account, password=password, purpose="management")
        if await self.rpc("CreateSession", login, cookies=cookies) != {"purpose": "management"}:
            raise DirectoryUnavailable("Expected a management session")
        try:
            query = dict(resource="agent", filter=dict(username=self.account), limit=2)
            page = await self.rpc("Query", query, cookies=cookies)
            if len(page["items"]) != 1 or "nextCursor" in page or page["items"][0]["username"] != self.account:
                raise DirectoryUnavailable("Expected exactly one Agent belonging to this account")
            agent = page["items"][0]
            local = (previous is not None and previous.account == self.account
                     and previous.agent == agent["name"] and previous.route == agent["route"]
                     and previous.version == agent.get("bindingVersion")
                     and agent.get("keys") == [dict(kid=previous.kid, publicKey=previous.public_key)])
            if agent["route"] and not replace and not local:
                raise DirectoryUnavailable("OPA_REBIND_REQUIRED: Agent is already online")
            return agent["name"]
        finally:
            if await self.rpc("CloseSession", {}, cookies=cookies) != {"closed": True}:
                raise DirectoryUnavailable("Incomplete management logout")

    async def login(self, password, agent=None):
        params = dict(username=self.account, password=password)
        if agent:
            params["agents"] = [agent]
        result = await self.rpc("CreateSession", params)
        if result["purpose"] != "binding":
            raise DirectoryUnavailable("Expected a business session")
        self.token = result["accessToken"]
        if (len(result["agents"]) != 1 or (agent and result["agents"] != [agent])
                or epoch(result["sessionExpiresAt"]) <= self.clock()):
            await self.close()
            raise DirectoryUnavailable("Unexpected binding identity or expired token")
        self.agent = result["agents"][0]
        self.session_end = epoch(result["sessionExpiresAt"])

    async def current_user(self):
        page = await self.rpc("Query", dict(resource="user", filter=dict(username=self.account)))
        users = page["items"]
        if (len(users) != 1 or "nextCursor" in page or users[0]["username"] != self.account
                or not users[0]["enabled"]):
            raise DirectoryUnavailable("Unexpected Registry account")
        user = users[0]
        # Personal Web discovers the owner through a separate management session.
        # A binding may query that owner only after its first accepted heartbeat.
        if self.expected_user_revision is not None and (
                user["userRevision"] != self.expected_user_revision or user["defaultAgent"] != self.agent):
            self.login_required = True
            raise PermissionError("account changed during login")
        return user

    def control(self, method, params):
        header = {"alg": "EdDSA", "kid": self.kid}
        body = dict(aud=self.endpoint, tokenHash="sha256:" + hashlib.sha256(self.token.encode()).hexdigest(),
                    method=method, params=params, sig=header)
        raw = rfc8785.dumps(body)
        signature = self.key.sign(CONTROL_PREFIX + raw)
        return dict(params, sig=dict(header, value=urlsafe_b64encode(signature).decode().rstrip("=")))

    async def heartbeat(self, route):
        if not isinstance(route, str) or not ROUTE.fullmatch(route):
            raise ValueError("Invalid Relay route")
        # A lost reply may already have committed. Replay precisely that operation
        # before publishing a newer route with the next sequence number.
        while True:
            if self.pending is None:
                params = {"seq": self.seq + 1}
                if route != self.route or self.expiry <= self.clock():
                    params["route"] = route
                if self.seq:
                    params = self.control("ReportHeartbeat", params)
                else:
                    params["publicKeys"] = [self.public_key]
                self.pending = params
            params = self.pending
            result = await self.rpc("ReportHeartbeat", params)
            kids = result["kids"]
            version = result["bindingVersion"]
            if (result["agents"] != [self.agent] or len(kids) != 1
                    or (self.kid and kids != [self.kid])
                    or ("route" not in params and version != self.version)
                    or ("route" in params and version <= self.version)):
                raise DirectoryUnavailable("Registry changed agent, signing key or binding version")
            self.pending = None
            self.seq, self.kid, self.version = params["seq"], kids[0], version
            self.route = params.get("route", self.route)
            self.expiry = epoch(result["expiresAt"])
            if self.expiry <= self.clock():
                raise DirectoryUnavailable("Registry lease expired")
            self.next_renewal = self.clock() + 30
            if self.route == route:
                return

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        if self.token:
            try:
                if self.pending:
                    await self.heartbeat(self.pending.get("route", self.route))
                params = self.control("CloseSession", {"seq": self.seq + 1}) if self.seq else {}
                if await self.rpc("CloseSession", params) != {"agents": []}:
                    raise DirectoryUnavailable("Incomplete logout")
            except Exception as exc:
                log.warning("Registry logout failed (%s)", type(exc).__name__)
                return False
            finally:
                self.token = None
                self.expiry = 0
        return True

    def sign(self, account, data):
        if account != self.account or self.clock() >= self.expiry:
            raise ValueError("No active registry lease")
        return self.key.sign(data)


async def check_login(client, origin, username, password):
    """Check the default Agent and cancel the pending login without publishing."""
    session = RegistrySession(client, origin, None, username, None, None)
    await session.login(password)
    if await session.rpc("CloseSession", {}) != {"agents": []}:
        raise DirectoryUnavailable("Pending login cancellation failed")
    return session.agent
