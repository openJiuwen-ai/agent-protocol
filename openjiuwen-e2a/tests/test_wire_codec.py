# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentServer 与 Gateway 之间的线上编解码：E2A 响应帧与旧结构互转。"""

import json
from enum import Enum

from e2a import (
    AgentResponse,
    AgentResponseChunk,
    encode_agent_chunk_for_wire,
    encode_agent_response_for_wire,
    is_e2a_response_wire_dict,
    parse_agent_server_wire_chunk,
    parse_agent_server_wire_unary,
)


class _NonFiniteEnum(Enum):
    """Plain enum whose values can smuggle non-finite floats past a check that
    only inspects the top-level value."""

    NAN = float("nan")
    INF = float("inf")
    FINITE = 1.5


def test_unary_success_roundtrips_through_e2a_wire():
    response = AgentResponse(
        request_id="req-1", channel_id="web", ok=True, payload={"content": "hi"}
    )

    wire = encode_agent_response_for_wire(response, response_id="r1")

    assert is_e2a_response_wire_dict(wire)
    assert wire["response_kind"] == "e2a.complete"
    assert wire["is_final"] is True

    parsed = parse_agent_server_wire_unary(wire)

    assert (parsed.request_id, parsed.channel_id, parsed.ok) == ("req-1", "web", True)
    assert parsed.payload == {"content": "hi"}


def test_unary_error_roundtrips_through_e2a_wire():
    response = AgentResponse(
        request_id="req-2", channel_id="web", ok=False, payload={"error": "boom"}
    )

    wire = encode_agent_response_for_wire(response, response_id="r2")

    assert wire["response_kind"] == "e2a.error"

    parsed = parse_agent_server_wire_unary(wire)

    assert parsed.ok is False
    assert parsed.payload == {"error": "boom"}


def test_stream_complete_chunk_roundtrips_through_e2a_wire():
    chunk = AgentResponseChunk(
        request_id="req-3",
        channel_id="web",
        payload={"is_complete": True},
        is_complete=True,
    )

    wire = encode_agent_chunk_for_wire(chunk, response_id="r3", sequence=1)

    assert wire["response_kind"] == "e2a.complete"
    assert (wire["sequence"], wire["is_final"]) == (1, True)

    parsed = parse_agent_server_wire_chunk(wire)

    assert parsed.request_id == "req-3"
    assert parsed.is_complete is True


def test_is_e2a_response_wire_dict_rejects_missing_response_kind():
    frame = {"protocol_version": "1.0", "request_id": "req-1", "sequence": 0}

    assert is_e2a_response_wire_dict(frame) is False


def test_is_e2a_response_wire_dict_rejects_none_or_blank_response_kind():
    base = {"protocol_version": "1.0", "request_id": "req-1"}

    assert is_e2a_response_wire_dict({**base, "response_kind": None}) is False
    assert is_e2a_response_wire_dict({**base, "response_kind": "  "}) is False


def test_encode_chunk_replaces_non_finite_floats_with_null():
    chunk = AgentResponseChunk(
        request_id="req-non-finite",
        channel_id="web",
        payload={
            "nan": float("nan"),
            "inf": float("inf"),
            "negative_inf": float("-inf"),
            "finite": 1.5,
            "nested": [float("nan"), {"inf": float("inf")}],
            "enum_nan": _NonFiniteEnum.NAN,
            "enum_finite": _NonFiniteEnum.FINITE,
        },
        is_complete=False,
    )

    wire = encode_agent_chunk_for_wire(chunk, response_id="r4", sequence=2)

    assert wire["body"]["delta"] == {
        "nan": None,
        "inf": None,
        "negative_inf": None,
        "finite": 1.5,
        "nested": [None, {"inf": None}],
        "enum_nan": None,
        "enum_finite": 1.5,
    }
    # allow_nan=False 等价于 Java/JS/Go 严格解析器：线格式中不允许 NaN/Infinity。
    json.dumps(wire, allow_nan=False)


def test_encode_unary_replaces_non_finite_floats_with_null():
    response = AgentResponse(
        request_id="req-non-finite-unary",
        channel_id="web",
        ok=True,
        payload={
            "score": float("inf"),
            "metric": _NonFiniteEnum.NAN,
            "nested": [_NonFiniteEnum.INF],
        },
    )

    wire = encode_agent_response_for_wire(response, response_id="r5")

    assert wire["body"]["result"] == {
        "score": None,
        "metric": None,
        "nested": [None],
    }
    json.dumps(wire, allow_nan=False)
