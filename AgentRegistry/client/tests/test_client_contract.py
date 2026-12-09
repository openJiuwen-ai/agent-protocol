"""Shared HTTP contracts for the synchronous and asynchronous registry clients."""

import asyncio
import json
from collections import deque
from contextlib import asynccontextmanager
from inspect import isawaitable

import httpx
import pytest

from a2x_registry_client import A2XRegistryClient, AsyncA2XRegistryClient
from a2x_registry_client.errors import (
    A2XAuthorizationError,
    A2XTTLOutOfRangeError,
    NotFoundError,
    NotOwnedError,
    ServerError,
)
from a2x_registry_client.models import PatchResponse, RegisterResponse, Reservation


BASE = "/api/datasets/contract"
SERVICES = f"{BASE}/services"
RESERVATIONS = f"{BASE}/reservations"
HOLDER = f"{RESERVATIONS}/team%20lead"
CARD = {"name": "Translator", "description": "Converts text", "url": "https://agent.test/"}
REGISTERED = {"service_id": "agent-1", "dataset": "contract", "status": "registered"}
PATCHED = {"service_id": "agent-1", "dataset": "contract", "status": "updated"}
AGENTS = [{"service_id": "agent-1"}, {"service_id": "agent-2"}]


@pytest.fixture(params=["sync", "async"])
def exercise(request, monkeypatch):
    """Run a scenario through the SDK and match every outgoing HTTP request."""
    pending = deque()
    unexpected = []

    def expect(method, path, *, body=None, response=None, status=200):
        pending.append((method, path, body, response, status))

    def respond(req):
        if not pending:
            unexpected.append((req.method, str(req.url)))
            return httpx.Response(500)
        method, path, body, response, status = pending.popleft()
        assert req.method == method
        assert req.url.raw_path == path.encode("ascii")
        assert req.headers["Authorization"] == "Bearer contract-key"
        if body is None:
            assert req.content == b""
        else:
            assert json.loads(req.content) == body
        return httpx.Response(status, json=response)

    async def invoke(method, *args, **kwargs):
        result = method(*args, **kwargs)
        return await result if isawaitable(result) else result

    def run(scenario):
        transport = httpx.MockTransport(respond)
        options = {
            "base_url": "https://registry.test",
            "api_key": "contract-key",
            "ownership_file": False,
        }

        def install_mock(client_type):
            def build_http_client(**kwargs):
                return client_type(**kwargs, transport=transport)
            return build_http_client

        async def run_async():
            monkeypatch.setattr(httpx, "AsyncClient", install_mock(httpx.AsyncClient))
            async with AsyncA2XRegistryClient(**options) as client:
                await scenario(client, invoke, expect)

        async def run_sync():
            monkeypatch.setattr(httpx, "Client", install_mock(httpx.Client))
            with A2XRegistryClient(**options) as client:
                await scenario(client, invoke, expect)

        asyncio.run(run_async() if request.param == "async" else run_sync())
        assert not pending, f"requests not sent: {list(pending)}"
        assert not unexpected, f"unexpected requests: {unexpected}"

    return run


def expect_registration(expect, **response_fields):
    expect(
        "POST", f"{SERVICES}/a2a",
        body={"agent_card": CARD, "persistent": True},
        response={**REGISTERED, **response_fields},
    )


def expect_reservation(expect):
    expect(
        "POST", RESERVATIONS,
        body={
            "filters": {"description": "__BLANK__", "status": "online", "region": "east"},
            "n": 2,
            "ttl_seconds": 20,
            "holder_id": "team lead",
        },
        response={
            "holder_id": "team lead",
            "ttl_seconds": 20,
            "expires_at_unix": 1000.5,
            "reservations": AGENTS,
        },
    )


async def reserve(client, call, expect):
    expect_reservation(expect)
    return await call(
        client.reserve_blank_agents, "contract", n=2, ttl_seconds=20,
        holder_id="team lead", extra_filters={"region": "east"},
    )


def test_register_and_set_status_use_server_assigned_id(exercise):
    async def scenario(client, call, expect):
        expect_registration(expect, extra_server_field="ignored")
        registered = await call(client.register_agent, "contract", CARD)
        assert registered == RegisterResponse("agent-1", "contract", "registered")

        for status in ("busy", "online", "offline"):
            expect(
                "PUT", f"{SERVICES}/agent-1",
                body={"status": status},
                response={**PATCHED, "changed_fields": ["status"]},
            )
            result = await call(client.set_status, "contract", registered.service_id, status)
            assert result == PatchResponse("agent-1", "contract", "updated", ["status"])

    exercise(scenario)


def test_register_heartbeat_lease_and_update_fields(exercise):
    async def scenario(client, call, expect):
        service_id = "custom id"
        expect(
            "POST", f"{SERVICES}/a2a",
            body={"agent_card": CARD, "service_id": service_id, "persistent": True, "lease_ttl": 45},
            response={**REGISTERED, "service_id": service_id, "lease_ttl": 45, "lease_expires_at": 1234.5},
        )
        registered = await call(client.register_agent, "contract", CARD, service_id, lease_ttl=45)
        assert registered == RegisterResponse(service_id, "contract", "registered", 45, 1234.5)

        fields = {"description": "Updated description", "status": "busy"}
        expect(
            "PUT", f"{SERVICES}/custom%20id", body=fields,
            response={
                **PATCHED, "service_id": service_id,
                "changed_fields": ["description", "status"], "taxonomy_affected": True,
            },
        )
        updated = await call(client.update_agent, "contract", registered.service_id, fields)
        assert updated == PatchResponse(
            service_id, "contract", "updated", ["description", "status"], True,
        )

    exercise(scenario)


def test_non_persistent_registration_grants_no_local_ownership(exercise):
    async def scenario(client, call, expect):
        expect(
            "POST", f"{SERVICES}/a2a",
            body={"agent_card": CARD, "persistent": False}, response=REGISTERED,
        )
        registered = await call(client.register_agent, "contract", CARD, persistent=False)
        with pytest.raises(NotOwnedError):
            await call(client.set_status, "contract", registered.service_id, "busy")
        with pytest.raises(NotOwnedError):
            await call(client.release_my_lease, "contract", registered.service_id)

    exercise(scenario)


def test_rejected_registration_preserves_ttl_error_and_grants_no_ownership(exercise):
    async def scenario(client, call, expect):
        expect(
            "POST", f"{SERVICES}/a2a",
            body={"agent_card": CARD, "persistent": True, "service_id": "agent-1", "lease_ttl": 5},
            status=400,
            response={"detail": {"code": "ttl_out_of_range", "min_ttl": 10, "max_ttl": 60}},
        )
        with pytest.raises(A2XTTLOutOfRangeError) as error:
            await call(client.register_agent, "contract", CARD, "agent-1", lease_ttl=5)
        assert (error.value.min_ttl, error.value.max_ttl) == (10, 60)
        with pytest.raises(NotOwnedError):
            await call(client.update_agent, "contract", "agent-1", {"status": "busy"})

    exercise(scenario)


@pytest.mark.parametrize("status", ["unknown", "", None])
def test_invalid_status_fails_before_http(exercise, status):
    async def scenario(client, call, expect):
        expect_registration(expect)
        await call(client.register_agent, "contract", CARD)
        with pytest.raises(ValueError, match="status must be"):
            await call(client.set_status, "contract", "agent-1", status)

    exercise(scenario)


@pytest.mark.parametrize("method", ["set_status", "update_agent"])
def test_status_update_404_clears_ownership(exercise, method):
    async def scenario(client, call, expect):
        expect_registration(expect)
        await call(client.register_agent, "contract", CARD)
        expect(
            "PUT", f"{SERVICES}/agent-1", body={"status": "busy"},
            status=404, response={"detail": "service removed"},
        )
        value = "busy" if method == "set_status" else {"status": "busy"}
        with pytest.raises(NotFoundError, match="service removed"):
            await call(getattr(client, method), "contract", "agent-1", value)
        with pytest.raises(NotOwnedError):
            await call(client.set_status, "contract", "agent-1", "online")

    exercise(scenario)


def test_forbidden_status_update_keeps_ownership(exercise):
    async def scenario(client, call, expect):
        expect_registration(expect)
        await call(client.register_agent, "contract", CARD)
        expect(
            "PUT", f"{SERVICES}/agent-1", body={"status": "busy"},
            status=403, response={"detail": "forbidden"},
        )
        with pytest.raises(A2XAuthorizationError):
            await call(client.set_status, "contract", "agent-1", "busy")
        expect("PUT", f"{SERVICES}/agent-1", body={"status": "online"}, response=PATCHED)
        assert await call(client.set_status, "contract", "agent-1", "online") == PatchResponse(
            "agent-1", "contract", "updated",
        )

    exercise(scenario)


def test_reserve_extend_and_release_holder(exercise):
    async def scenario(client, call, expect):
        reservation = await reserve(client, call, expect)
        assert isinstance(reservation, Reservation)
        assert reservation.dataset == "contract"
        assert reservation.holder_id == "team lead"
        assert reservation.agents == AGENTS
        assert (reservation.ttl_seconds, reservation.expires_at_unix) == (20, 1000.5)

        expect(
            "POST", f"{HOLDER}/extend", body={"ttl_seconds": 60},
            response={"expires_at_unix": 1060.5},
        )
        assert await call(client.extend_reservation, reservation, ttl_seconds=60) == 1060.5
        assert (reservation.ttl_seconds, reservation.expires_at_unix) == (60, 1060.5)

        expect("DELETE", HOLDER, response={"released": ["agent-1", "agent-2"]})
        assert await call(client.release_reservation, reservation) == ["agent-1", "agent-2"]
        expect("DELETE", HOLDER, response={"released": []})
        assert await call(client.release_reservation, reservation) == []

    exercise(scenario)


def test_extend_expired_reservation_keeps_last_known_expiry(exercise):
    async def scenario(client, call, expect):
        reservation = await reserve(client, call, expect)
        expect(
            "POST", f"{HOLDER}/extend", body={"ttl_seconds": 30},
            status=404, response={"detail": "reservation expired"},
        )
        with pytest.raises(NotFoundError, match="reservation expired"):
            await call(client.extend_reservation, reservation)
        assert (reservation.ttl_seconds, reservation.expires_at_unix) == (20, 1000.5)

    exercise(scenario)


@pytest.mark.parametrize("ttl_seconds", [0, -1, 2.5])
def test_invalid_extension_ttl_fails_before_http(exercise, ttl_seconds):
    async def scenario(client, call, expect):
        reservation = await reserve(client, call, expect)
        with pytest.raises(ValueError, match="ttl_seconds must be"):
            await call(client.extend_reservation, reservation, ttl_seconds)
        assert (reservation.ttl_seconds, reservation.expires_at_unix) == (20, 1000.5)

    exercise(scenario)


def test_release_selected_services_reports_only_released_ids(exercise):
    async def scenario(client, call, expect):
        reservation = await reserve(client, call, expect)
        assert await call(client.release_reservation, reservation, []) == []
        expect("DELETE", f"{HOLDER}/missing%20id", response={"released": []})
        expect("DELETE", f"{HOLDER}/agent-2", response={"released": ["agent-2"]})
        assert await call(client.release_reservation, reservation, ["missing id", "agent-2"]) == ["agent-2"]

    exercise(scenario)


def test_partial_release_failure_can_be_retried(exercise):
    async def scenario(client, call, expect):
        reservation = await reserve(client, call, expect)
        targets = ["agent-1", "agent-2"]
        expect("DELETE", f"{HOLDER}/agent-1", response={"released": ["agent-1"]})
        expect("DELETE", f"{HOLDER}/agent-2", status=503, response={"detail": "retry later"})
        with pytest.raises(ServerError, match="retry later"):
            await call(client.release_reservation, reservation, targets)

        expect("DELETE", f"{HOLDER}/agent-1", response={"released": []})
        expect("DELETE", f"{HOLDER}/agent-2", response={"released": ["agent-2"]})
        assert await call(client.release_reservation, reservation, targets) == ["agent-2"]

    exercise(scenario)


def test_registered_agent_releases_its_lease_idempotently(exercise):
    async def scenario(client, call, expect):
        expect_registration(expect)
        await call(client.register_agent, "contract", CARD)
        expect("DELETE", f"{SERVICES}/agent-1/lease", response={"released": True})
        assert await call(client.release_my_lease, "contract", "agent-1") is True
        expect("DELETE", f"{SERVICES}/agent-1/lease", response={"released": False})
        assert await call(client.release_my_lease, "contract", "agent-1") is False

    exercise(scenario)


@asynccontextmanager
async def reservation_scope(client, reservation):
    if isinstance(client, AsyncA2XRegistryClient):
        async with reservation as handle:
            yield handle
    else:
        with reservation as handle:
            yield handle


@pytest.mark.parametrize("explicit_release", [False, True])
def test_reservation_context_releases_once_on_body_failure(exercise, explicit_release):
    async def scenario(client, call, expect):
        reservation = await reserve(client, call, expect)
        expect("DELETE", HOLDER, response={"released": ["agent-1", "agent-2"]})
        with pytest.raises(RuntimeError, match="negotiation failed"):
            async with reservation_scope(client, reservation) as handle:
                assert handle is reservation
                if explicit_release:
                    assert await call(client.release_reservation, handle) == ["agent-1", "agent-2"]
                raise RuntimeError("negotiation failed")

    exercise(scenario)
