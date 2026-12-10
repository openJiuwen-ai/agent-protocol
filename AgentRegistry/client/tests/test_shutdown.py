"""Regression tests for shutdown request timeouts and cleanup."""

import asyncio
import json
from contextlib import asynccontextmanager
from inspect import isawaitable

import httpx
import pytest

from a2x_registry_client import A2XRegistryClient, AsyncA2XRegistryClient
from a2x_registry_client.errors import A2XConnectionError


BASE_URL = "http://registry.test"
CLIENT_TIMEOUT = 9.0
DATASET = "test-dataset"
SERVICE_PATH = f"/api/datasets/{DATASET}/services"


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def client_with_handler(request):
    @asynccontextmanager
    async def open_client(handler):
        transport = httpx.MockTransport(handler)
        options = dict(base_url=BASE_URL, timeout=CLIENT_TIMEOUT)
        if request.param:
            async with AsyncA2XRegistryClient(
                **options, api_key="test-key", ownership_file=False,
            ) as client:
                await client._transport._client.aclose()
                client._transport._client = httpx.AsyncClient(**options, transport=transport)
                yield client
        else:
            with A2XRegistryClient(
                **options, api_key="test-key", ownership_file=False,
            ) as client:
                client._transport._client.close()
                client._transport._client = httpx.Client(**options, transport=transport)
                yield client

    return open_client


async def call(method, *args, **kwargs):
    result = method(*args, **kwargs)
    return await result if isawaitable(result) else result


def assert_request_timeout(request, seconds):
    assert request.extensions["timeout"] == {
        "connect": seconds, "read": seconds, "write": seconds, "pool": seconds,
    }


@pytest.mark.parametrize("permanent", [False, True], ids=["revoke", "deregister"])
@pytest.mark.parametrize("timeout", [None, 0.25], ids=["default", "override"])
def test_shutdown_applies_timeout_per_request(client_with_handler, permanent, timeout):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"service_id": "primary", "status": "deregistered"})

    async def scenario():
        async with client_with_handler(respond) as client:
            client._owned.add(DATASET, "primary")
            client._owned.add(DATASET, "other")
            options = {} if timeout is None else {"timeout": timeout}

            result = await call(
                client.shutdown, sids=[(DATASET, "primary")], permanent=permanent, **options,
            )

            assert result == {"revoked": [(DATASET, "primary")], "errors": []}
            assert client._owned.contains(DATASET, "primary") is (not permanent)
            assert len(requests) == 1
            request = requests[0]
            assert request.method == "DELETE"
            if permanent:
                assert request.url.path == f"{SERVICE_PATH}/primary"
                assert request.content == b""
            else:
                assert request.url.path == f"{SERVICE_PATH}/primary/heartbeat"
                assert json.loads(request.content) == {"permanent": False}
            assert_request_timeout(request, 2.0 if timeout is None else timeout)

            await call(client.deregister_agent, DATASET, "other")
            assert requests[1].url.path == f"{SERVICE_PATH}/other"
            assert_request_timeout(requests[1], CLIENT_TIMEOUT)

    asyncio.run(scenario())


@pytest.mark.parametrize("permanent", [False, True], ids=["revoke", "deregister"])
@pytest.mark.parametrize("raise_on_error", [False, True], ids=["continue", "raise"])
def test_shutdown_handles_timeout_during_batch(client_with_handler, permanent, raise_on_error):
    targets = [(DATASET, "slow"), (DATASET, "healthy")]
    paths = []

    def respond(request):
        paths.append(request.url.path)
        assert_request_timeout(request, 0.25)
        if len(paths) == 1:
            raise httpx.ReadTimeout("shutdown request timed out", request=request)
        return httpx.Response(200, json={"service_id": "healthy", "status": "deregistered"})

    async def scenario():
        async with client_with_handler(respond) as client:
            for dataset, service_id in targets:
                client._owned.add(dataset, service_id)
            options = {
                "sids": targets, "permanent": permanent, "timeout": 0.25,
                "raise_on_error": raise_on_error,
            }
            if raise_on_error:
                with pytest.raises(A2XConnectionError, match="ReadTimeout: shutdown request timed out"):
                    await call(client.shutdown, **options)
            else:
                with pytest.warns(UserWarning, match="cleanup left 1 errors"):
                    result = await call(client.shutdown, **options)
                assert result == {
                    "revoked": [(DATASET, "healthy")],
                    "errors": [(DATASET, "slow", "ReadTimeout: shutdown request timed out")],
                }

            assert client._owned.contains(DATASET, "slow")
            assert client._owned.contains(DATASET, "healthy") is (raise_on_error or not permanent)
            suffix = "" if permanent else "/heartbeat"
            attempted = targets[:1] if raise_on_error else targets
            assert paths == [f"{SERVICE_PATH}/{sid}{suffix}" for _, sid in attempted]

    asyncio.run(scenario())
