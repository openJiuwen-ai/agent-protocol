import asyncio
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from opa_service.messaging import OPAMessaging, Undelivered
from opa_service.relay import binding_address, route_prefix


def test_relay_binding_selects_full_tenant():
    url = "wss://registry.example:9001/opa/v1/relay"
    tenant = "r-" + "a" * 32 + "/bob/desktop"
    interface = {"url": url, "tenant": tenant, "protocolVersion": "1.0",
                 "protocolBinding": "https://opa.example/bindings/http-ws-relay/v1"}
    assert binding_address({"data": {"supportedInterfaces": [interface]}}, url) == tenant
    assert binding_address({"data": {"supportedInterfaces": [interface]}}, url + "2") is None
    assert route_prefix(tenant) == tenant.split("/")[0]
    with pytest.raises(ValueError):
        route_prefix(tenant.split("/")[0])


def test_relay_signature_allows_three_seconds_of_clock_skew():
    key = Ed25519PrivateKey.generate()
    public_key = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    card = {"identifier": "agent-alice", "data": {
        "supportedInterfaces": [{}],
        "capabilities": {"extensions": [{"params": {
            "messagePublicKey": urlsafe_b64encode(public_key).decode(),
        }}]},
    }}

    async def find_account(account):
        assert account == "alice"
        return card

    messaging = object.__new__(OPAMessaging)
    messaging.directory = SimpleNamespace(find_account=find_account)
    messaging.signer = lambda sender, data: key.sign(data)

    async def check():
        now = datetime.now(timezone.utc)
        for start, end, error in [(2.5, 62.5, None), (-62.5, -2.5, None),
                                  (4, 64, "message_from_future"), (-64, -4, "message_expired")]:
            envelope = messaging._message("relay-rpc", "alice", "bob", [], task="rpc", agent="agent-alice")
            envelope["created_at"] = (now + timedelta(seconds=start)).isoformat()
            envelope["valid_until"] = (now + timedelta(seconds=end)).isoformat()
            messaging._sign(envelope)
            if error:
                with pytest.raises(Undelivered) as rejected:
                    await messaging._verify(envelope)
                assert rejected.value.reason == error
            else:
                assert await messaging._verify(envelope) == card

    asyncio.run(check())
