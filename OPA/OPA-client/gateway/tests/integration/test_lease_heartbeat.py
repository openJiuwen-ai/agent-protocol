"""Exercise the patched Gateway lifecycle against the registry contract."""

import asyncio
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from opa_gateway_plugins.native_gateway.runtime import OPARuntime
from opa_service.credentials import RegistryCredentials
from opa_service.lease_heartbeat import LeaseHeartbeat


@pytest.mark.asyncio
async def test_gateway_lease_heartbeat(tmp_path):
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "message.pem"
    path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    public_key = LeaseHeartbeat.read_public_key(path)
    issuer = "https://registry.test"
    identity = issuer, "acme", "alice"
    interfaces = [{"url": "https://gateway.test/a2a", "tenant": "alice",
                   "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}]
    local = dict(organization="acme", supported_interfaces=interfaces,
                 private_key_file=path, health_url="https://gateway.test/health")
    credentials = RegistryCredentials(tmp_path / "leases.db", encrypt=json.dumps, decrypt=json.loads)
    credentials.save_access(
        identity, "access", expires_at=time.time() + 60, issued_at=time.time(), member_instance="id",
    )

    def bind(version, enabled=True):
        credentials.save_lease(
            identity, "access", lease_token=f"lease-{version}", binding_version=version,
            heartbeat_enabled=enabled, interfaces=interfaces, public_key=public_key,
        )

    codes = iter((503, 204, 409, 204, 409, 204))
    requests = []
    healthy = True

    def registry(request):
        if request.method == "GET":
            assert str(request.url) == local["health_url"]
            return httpx.Response(204 if healthy else 503)
        assert request.method == "PUT"
        requests.append((request.url.path, request.headers["authorization"], json.loads(request.content)))
        code = next(codes)
        if code == 409:
            error = "STALE_SEQUENCE" if len(requests) == 3 else "BINDING_REPLACED"
            return httpx.Response(code, json={"errorCode": error})
        return httpx.Response(code)

    runtime = OPARuntime({})
    runtime.http = httpx.AsyncClient(transport=httpx.MockTransport(registry))
    runtime.lease_heartbeat = LeaseHeartbeat(issuer, runtime.http, credentials, {"alice": local})
    worker = runtime.lease_heartbeat
    await runtime.start()
    await runtime.start()
    task = worker.tasks["alice"]
    try:
        bind(1, enabled=False)
        await worker.tick(identity, local)
        bind(2)
        await worker.tick(identity, {**local, "supported_interfaces": [{**interfaces[0], "tenant": "bob"}]})
        await worker.tick(identity, local)
        bind(2)  # Retrying a registration preserves renewal progress.
        await worker.tick(identity, local)
        await worker.tick(identity, local)
        healthy = False
        await worker.tick(identity, local)
        healthy = True
        await worker.tick(identity, local)
        await worker.tick(identity, local)
        await worker.tick(identity, local)  # Terminal for V2.
        bind(3)
        await worker.tick(identity, local)
        assert requests == [
            (f"/opa/v1/leases/alice/{version}", f"Bearer lease-{version}", {"seq": seq})
            for version, seq in [(2, 2), (2, 2), (2, 3), (2, 4), (2, 5), (3, 2)]
        ]
    finally:
        await asyncio.sleep(0)
        await runtime.close()
    assert task.cancelled()
    assert runtime.http.is_closed
