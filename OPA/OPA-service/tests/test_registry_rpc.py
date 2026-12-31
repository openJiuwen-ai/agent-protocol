"""Control-plane protocol tests. No real registry, users or Relay."""
import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from opa_service.directory import DirectoryUnavailable
from opa_service.relay import binding_address
from opa_service.core.registry_directory import RegistryDirectory


def encode_public_key(key):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    der = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return base64.urlsafe_b64encode(der).decode("ascii").rstrip("=")


@pytest.mark.asyncio
async def test_registry_lifecycle():
    key = Ed25519PrivateKey.generate()
    public = encode_public_key(key)
    route = "r-" + "a" * 32
    url = "https://registry.example/opa/v1/center"
    relay_url = "wss://example.org/opa/v1/relay"
    expires = "2099-01-01T00:00:00Z"
    calls = []
    profile = dict(username="alice", name="Alice's assistant", agent="alice-work", route=route, bindingVersion=1,
                   displayName="Alice", description="", skills=[],
                   keys=[dict(publicKey=public, kid="k1")], expiresAt=expires)

    def handle(request):
        row = json.loads(request.content)
        assert str(request.url) == url
        method, params = row["method"], row["params"]
        calls.append(method)
        if params.get("purpose") == "management":
            assert "cookie" not in request.headers and "authorization" not in request.headers
            return httpx.Response(200, headers={"Set-Cookie": "opa_session=manage; Secure; Path=/opa/v1/center"},
                                  json=dict(jsonrpc="2.0", id=row["id"], result=dict(purpose="management")))
        if "cookie" in request.headers:
            assert request.headers["cookie"] == "opa_session=manage" and "authorization" not in request.headers
            if method == "Query":
                assert params["resource"] == "agent"
                result = dict(items=[dict(username="alice", name="alice-work", description="test",
                                          route=None, revision="rev-1")])
            else:
                assert method == "CloseSession"
                result = dict(closed=True)
        elif method == "CreateSession":
            assert "authorization" not in request.headers
            assert params == dict(username="alice", password="test", agents=["alice-work"])
            result = dict(purpose="binding", agents=["alice-work"], accessToken="token", sessionExpiresAt=expires)
        else:
            assert request.headers["authorization"] == "Bearer token"
            if params.get("seq", 0) > 1:
                sig = params.pop("sig")
                signature = base64.urlsafe_b64decode(sig.pop("value") + "==")
                assert sig == dict(alg="EdDSA", kid="k1")
                signed = dict(aud=url, method=method, params=params, sig=sig,
                              tokenHash="sha256:" + hashlib.sha256(b"token").hexdigest())
                key.public_key().verify(signature, b"OPA3-CONTROL\n" + json.dumps(
                    signed, separators=(",", ":"), sort_keys=True).encode())
            if method == "ReportHeartbeat":
                if params["seq"] == 1:
                    assert params == dict(seq=1, route=route, publicKeys=[public])
                elif params["seq"] == 2:
                    assert params == dict(seq=2)
                else:
                    assert params == dict(seq=3, route="r-" + "b" * 32)
                result = dict(kids=["k1"], agents=["alice-work"], expiresAt=expires, bindingVersion=2 if params["seq"] == 3 else 1)
            elif method == "Query":
                assert params["resource"] == "profile"
                result = dict(items=[profile])
            else:
                assert method == "CloseSession" and params == dict(seq=4)
                result = dict(agents=[])
        return httpx.Response(200, json=dict(jsonrpc="2.0", id=row["id"], result=result))

    relay = SimpleNamespace(wait_ready=AsyncMock(), connection_route=route,
                            tenant=lambda name: f"{route}/{name}/gateway-{name}")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        registry = RegistryDirectory(client, "https://registry.example", relay_url, "alice", key, public)
        await registry.start(relay, "test")
        try:
            with pytest.raises(DirectoryUnavailable):
                await registry.find_account("bob")
            card = (await registry.search("Alice", 1))[0]["agent"]
            assert binding_address(card, relay_url) == relay.tenant("alice")
            key.public_key().verify(registry.sign("alice", b"message"), b"message")
            await registry.heartbeat(route)
            await registry.heartbeat("r-" + "b" * 32)
        finally:
            await registry.close()
        assert calls[-1] == "CloseSession"
        with pytest.raises(ValueError):
            registry.sign("alice", b"message")


@pytest.mark.asyncio
async def test_profile_routes_and_signed_relay_between_two_accounts():
    from opa_service.messaging import OPAMessaging
    from opa_service.transport import transport_config

    url = "wss://relay.example/opa/v1/relay"
    profiles, participants = {}, {}
    for account, prefix in (("alice", "a"), ("bob", "b")):
        key = Ed25519PrivateKey.generate()
        public = encode_public_key(key)
        directory = RegistryDirectory(None, "https://registry.example", url, account, key, public)
        directory.expiry = 4070908800
        profiles[account] = dict(username=account, name=account + "-profile", agent=account + "-work",
                                 route="r-" + prefix * 32, keys=[dict(kid=prefix, publicKey=public)],
                                 expiresAt="2099-01-01T00:00:00Z")

        async def query(method, params):
            assert method == "Query" and params["resource"] == "profile"
            return {"items": [profiles[params["filter"]["username"]]]}

        directory.rpc = query
        node = "gateway-" + account
        participants[account] = OPAMessaging(
            directory, None, node=node, identities={account: account}, local_accounts=[account],
            signing_keys={}, peers={}, state_store=None, signer=directory.sign, signing_accounts=[account],
            transport_config=transport_config(node, {"relay_url": url}))
        participants[account].transport.relay.connection_route = profiles[account]["route"]

    for sender, recipient in (("alice", "bob"), ("bob", "alice")):
        outgoing, incoming = participants[sender], participants[recipient]
        destination = binding_address(await outgoing.directory.find_account(recipient), url)
        assert destination == incoming.transport.relay.tenant(recipient)
        source = outgoing.transport.relay.tenant(sender)
        message = await outgoing.sign_relay(sender, recipient, source, destination, {"id": "t1"})
        assert binding_address(await incoming._verify(message), url) == source


@pytest.mark.asyncio
async def test_login_probe_cancels_pending_and_rejects_mismatched_id():
    from opa_service.core.registry import check_login

    calls = []

    def handle(request):
        body = json.loads(request.content)
        calls.append(body["method"])
        assert request.url.path == "/opa/v1/center"
        assert "cookie" not in request.headers
        if body["method"] == "CreateSession":
            assert "authorization" not in request.headers
            result = dict(agents=["alice-work"], purpose="binding", accessToken="pending",
                          sessionExpiresAt="2099-01-01T00:00:00Z")
        else:
            assert body["params"] == {} and request.headers["authorization"] == "Bearer pending"
            result = dict(agents=[])
        return httpx.Response(200, json=dict(jsonrpc="2.0", id=body["id"] if len(calls) < 3 else "stale",
                                             result=result))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), cookies={"opa_session": "other"}) as client:
        assert await check_login(client, "https://registry.example", "alice", "test") == "alice-work"
        with pytest.raises(DirectoryUnavailable):
            await check_login(client, "https://registry.example", "alice", "test")
    assert calls == ["CreateSession", "CloseSession", "CreateSession"]


@pytest.mark.asyncio
async def test_online_agent_is_not_replaced_or_published_by_default():
    registry = RegistryDirectory(None, "https://registry.example", None, "alice", None, None)
    row = dict(username="alice", name="alice-work", route="r-" + "a" * 32)
    registry.rpc = AsyncMock(side_effect=[{"purpose": "management"}, {"items": [row]}, {"closed": True}])
    with pytest.raises(DirectoryUnavailable, match="OPA_REBIND_REQUIRED"):
        await registry.start(SimpleNamespace(wait_ready=AsyncMock()), "test")
    assert [call.args[0] for call in registry.rpc.await_args_list] == ["CreateSession", "Query", "CloseSession"]
    assert registry.token is None and registry.worker is None


@pytest.mark.asyncio
async def test_unknown_heartbeat_replays_the_same_sequence_before_route_change():
    key = Ed25519PrivateKey.generate()
    registry = RegistryDirectory(None, "https://registry.example", None, "alice", key,
                                 encode_public_key(key))
    registry.agent, registry.token = "alice-work", "token"
    result = dict(kids=["k1"], agents=["alice-work"], expiresAt="2099-01-01T00:00:00Z")
    registry.rpc = AsyncMock(side_effect=[DirectoryUnavailable("lost response"),
                                          dict(result, bindingVersion=1), dict(result, bindingVersion=2)])
    with pytest.raises(DirectoryUnavailable):
        await registry.heartbeat("r-" + "a" * 32)
    await registry.heartbeat("r-" + "b" * 32)
    first, replay, changed = [call.args[1] for call in registry.rpc.await_args_list]
    assert replay == first and first["seq"] == 1
    assert changed["seq"] == 2 and changed["route"] == registry.route and "sig" in changed


def test_packaged_registry_contracts_match_center_openapi():
    from pathlib import Path
    import runpy
    from opa_service.core.protocol import SCHEMA

    package = Path(__file__).parents[1] / "scripts/package_contracts.py"
    assert SCHEMA == runpy.run_path(str(package))["schema"]()
