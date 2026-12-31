"""OPATool client acknowledgement contract."""

import pytest

from opa_tool.client import OPAToolClient


@pytest.mark.asyncio
async def test_opa_tool_client_ignores_wrong_session_and_accepts_one_ack():
    client = None

    async def push(frame):
        call_id = frame["payload"]["id"]
        ack = {"call_id": call_id, "ok": True, "result": {"agent": None}}
        assert not client.on_call_ack({**ack, "session": "wrong"})["ack"]
        assert client.on_call_ack({**ack, "session": "session"})["ack"]
        assert not client.on_call_ack({**ack, "session": "session"})["ack"]

    client = OPAToolClient(push)
    assert await client.invoke("session", "opa_find", {"name": "bob"}) == {
        "is_error": False, "content": {"agent": None},
    }
