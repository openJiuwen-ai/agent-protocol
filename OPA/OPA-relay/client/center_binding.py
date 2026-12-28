"""Single-Agent OPA-center binding for the Relay test client. No credentials on disk."""

import asyncio
import base64
from datetime import datetime
import getpass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import time
from urllib.parse import urlsplit
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PATH = "/opa/v1/center"


class BindingLost(RuntimeError):
    """Stop the receiver. Never reclaim a superseded Agent by logging in again."""

    def __init__(self, code):
        self.code = code
        super().__init__(f"Center: {code}")


def _b64(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _expiry(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise BindingLost("invalid timestamp") from exc
    if stamp.tzinfo is None:
        raise BindingLost("timestamp lacks timezone")
    return stamp.timestamp()


class Binding:
    """One subscriber and a single serialized stream of heartbeat/close operations."""

    def __init__(self, center_url: str, username: str, state: Path | None,
                 ca: str | None, agent: str | None = None):
        # Keep the state argument for callers of the original test client.
        # V3 keys are ephemeral and never read from the receiver's state directory.
        origin = urlsplit(center_url)
        if (origin.scheme != "https" or not origin.hostname or origin.path not in ("", "/", PATH)
                or origin.username is not None or origin.password is not None
                or origin.query or origin.fragment or origin.port == 0):
            raise ValueError(f"--center requires an HTTPS origin or the {PATH} URL")
        if not re.fullmatch(r"[A-Za-z0-9.-]+", username) or username in {".", ".."}:
            raise ValueError("--username requires the account without its domain")
        if agent is not None and not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", agent):
            raise ValueError("--agent requires a valid Agent name")
        self._host = origin.hostname.encode("idna").decode("ascii")
        self._port = origin.port
        host = f"[{self._host}]" if ":" in self._host else self._host
        port = "" if self._port in (None, 443) else f":{self._port}"
        self._url = f"https://{host}{port}{PATH}"
        self._tls = ssl.create_default_context(cafile=ca)
        self._username = username.lower()
        self._agent = agent
        self._access = None
        self._key = None
        self._kid = None
        self._pending = None
        self._seq = 1
        self._lease_end = 0
        self.version = None
        self._ready = asyncio.Event()

    def _request(self, request, token):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn = http.client.HTTPSConnection(self._host, self._port, context=self._tls, timeout=8)
        try:
            conn.request("POST", PATH, json.dumps(request).encode(), headers)
            response = conn.getresponse()
            if response.status >= 500:
                raise ConnectionError(f"Center HTTP {response.status}")
            if response.status != 200:
                raise BindingLost(f"HTTP {response.status}")
            return json.loads(response.read())
        except ssl.SSLCertVerificationError as exc:
            raise ValueError("Center TLS certificate verification failed") from exc
        except (ValueError, http.client.HTTPException) as exc:
            raise ConnectionError("Center response incomplete") from exc
        finally:
            conn.close()

    async def _rpc(self, method, params, connected=None):
        # Retry only idempotent operations, keeping the signature and seq but
        # changing the transport id. Never infer the result from a dropped reply.
        attempts = 1 if method == "CreateSession" else 2
        for i in range(attempts):
            if self._access and time.time() >= self._session_end:
                raise BindingLost("session expired")
            if connected and not connected():
                raise ConnectionError("Relay disconnected during publication")
            packet = {"jsonrpc": "2.0", "id": uuid4().hex, "method": method, "params": params}
            try:
                response = await asyncio.to_thread(self._request, packet, self._access)
                if (not isinstance(response, dict) or response.get("jsonrpc") != "2.0"
                        or response.get("id") != packet["id"]):
                    raise ConnectionError("Unmatched Center response")
                if "error" in response:
                    raise BindingLost(response["error"]["data"]["errorCode"])
                return response["result"]
            except OSError:
                self._ready.clear()
                if i + 1 == attempts:
                    raise

    async def login(self):
        if self._access is not None:
            return
        password = (os.environ.get("OPA_CENTER_PASSWORD")
                    or getpass.getpass("Center password: "))
        params = {"username": self._username, "password": password}
        if self._agent:
            params["agents"] = [self._agent]
        result = await self._rpc("CreateSession", params)
        agents = result.get("agents")
        if (result.get("purpose") != "binding" or not isinstance(agents, list) or len(agents) != 1
                or not isinstance(agents[0], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", agents[0])
                or (self._agent and agents != [self._agent])):
            raise BindingLost("unexpected Agent")
        token = result.get("accessToken")
        end = _expiry(result.get("sessionExpiresAt"))
        if not isinstance(token, str) or not token.strip() or end <= time.time():
            raise BindingLost("invalid session")
        self._agent = agents[0]
        self._access = token
        self._session_end = end
        self._key = Ed25519PrivateKey.generate()

    async def query(self, **params):
        """Query the Center with the current binding session."""
        return await self._rpc("Query", params)

    def _signed(self, method, params):
        # Fixed ASCII member names, UTF-8 strings and safe integers only (JCS).
        header = {"alg": "EdDSA", "kid": self._kid}
        document = {"aud": self._url, "method": method, "params": params, "sig": header,
                    "tokenHash": "sha256:" + hashlib.sha256(self._access.encode()).hexdigest()}
        canonical = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        value = _b64(self._key.sign(b"OPA3-CONTROL\n" + canonical.encode()))
        return {**params, "sig": {**header, "value": value}}

    async def _finish_heartbeat(self, connected=None):
        # The original params remain available if the socket, thread or server
        # loses the response. No other operation may advance this sequence.
        try:
            result = await self._rpc("ReportHeartbeat", self._pending, connected)
        except BindingLost as exc:
            if exc.code != "LEASE_EXPIRED" or "route" in self._pending:
                raise
            self._pending = None  # a rejected heartbeat did not consume seq
            return False
        kids = result.get("kids")
        if (result.get("agents") != [self._agent] or not isinstance(kids, list) or len(kids) != 1
                or not isinstance(kids[0], str) or not kids[0].strip() or (self._kid and kids != [self._kid])):
            raise BindingLost("unexpected Agent or key")
        version = result.get("bindingVersion")
        end = _expiry(result.get("expiresAt"))
        if type(version) is not int or not 1 <= version < 2**53 or end > self._session_end:
            raise BindingLost("invalid lease")
        if self.version is not None:
            valid_version = version > self.version if "route" in self._pending else version == self.version
            if not valid_version:
                raise BindingLost("unexpected binding version")
        self._kid = kids[0]
        self.version = version
        self._lease_end = end
        self._seq += 1
        self._pending = None
        return True

    async def _recover(self, connected=None):
        if self._pending is None:
            return
        if self._seq == 1:
            # The first publication may not have reached the server. Cancel
            # first, so a dead route can never take over an existing binding.
            try:
                await self._cancel()
                return
            except BindingLost as exc:
                if exc.code != "INVALID_STATE":
                    raise
                # Already active. Replay seq=1 to get the assigned kid for the
                # signed reconnect/exit; never resume delivery on this old route.
            await self._finish_heartbeat()
            return
        if connected and connected():
            await self._finish_heartbeat(connected)
            return
        if "route" in self._pending:
            raise BindingLost("unconfirmed route change; confirm ownership before signing in again")
        # Replaying an uncommitted renewal early could prolong a dead route.
        remaining = self._lease_end - time.time()
        if remaining > 0:
            await asyncio.sleep(remaining)
        await self._finish_heartbeat()

    async def publish(self, relay_url: str, tenant: str, *, connected=None):
        """Accept a handshake route or legacy route/user/instance test address."""
        route = tenant.partition("/")[0]
        if not re.fullmatch(r"r-[0-9a-f]{32}", route):
            raise ValueError("Invalid relay route")
        self._ready.clear()
        await self._recover()
        await self.login()
        if connected and not connected():
            raise ConnectionError("Relay disconnected before publication")
        params = {"seq": self._seq, "route": route}
        if self._seq == 1:
            der = self._key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
            params["publicKeys"] = [_b64(der)]
            self._pending = params
        else:
            self._pending = self._signed("ReportHeartbeat", params)
        await self._finish_heartbeat(connected)
        if self._lease_end <= time.time() or (connected and not connected()):
            raise ConnectionError("Relay or lease expired during publication")
        self._ready.set()

    async def renew(self):
        if self._pending is None:
            self._pending = self._signed("ReportHeartbeat", {"seq": self._seq})
        if not await self._finish_heartbeat() or self._lease_end <= time.time():
            raise ConnectionError("Lease expired; reconnect before receiving")
        self._ready.set()

    async def wait_ready(self):
        """Pause the test receiver while a lost heartbeat is being resolved."""
        await self._ready.wait()
        if time.time() >= self._lease_end:
            raise ConnectionError("Inactive lease")

    async def maintain(self):
        while True:
            if time.time() >= self._session_end:
                raise BindingLost("session expired")
            async with asyncio.timeout(max(0, self._lease_end - time.time())):
                await asyncio.sleep(30)
                await self.renew()

    def _clear(self):
        self._access = self._key = self._kid = self._pending = self.version = None
        self._seq = 1
        self._lease_end = 0

    async def _cancel(self):
        if await self._rpc("CloseSession", {}) != {"agents": []}:
            raise BindingLost("unconfirmed cancellation")
        self._clear()

    async def close(self, *, connected=None):
        self._ready.clear()
        await self._recover(connected)
        if self._access is None:
            return
        if self._seq == 1:
            await self._cancel()
            return
        params = self._signed("CloseSession", {"seq": self._seq})
        if await self._rpc("CloseSession", params) != {"agents": []}:
            raise BindingLost("unconfirmed exit")
        self._clear()
