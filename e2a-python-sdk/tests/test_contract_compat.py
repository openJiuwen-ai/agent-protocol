# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Protocol compatibility matrix, golden fixtures, and boundary validation."""

import copy
import json
from pathlib import Path

import pytest

from e2a import (
    E2A_PROTOCOL_COMPATIBILITY,
    E2A_SUPPORTED_PROTOCOL_VERSIONS,
    E2AEnvelope,
    E2AResponse,
    compatible_e2a_protocol_versions,
    envelope_from_a2a_send_message,
    envelope_from_acp_jsonrpc,
    is_e2a_response_wire_dict,
    is_supported_e2a_protocol_version,
    validate_e2a_envelope_contract,
    validate_e2a_response_contract,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_protocol_version_compatibility_matrix() -> None:
    assert E2A_SUPPORTED_PROTOCOL_VERSIONS == ("1.0",)
    assert E2A_PROTOCOL_COMPATIBILITY["1.0"] == ("1.0",)
    assert compatible_e2a_protocol_versions("1.0") == ("1.0",)
    assert compatible_e2a_protocol_versions("0.9") == ()
    assert is_supported_e2a_protocol_version("1.0")
    assert not is_supported_e2a_protocol_version("1.1")
    assert not is_supported_e2a_protocol_version(None)


def test_golden_request_envelope_validates_and_roundtrips() -> None:
    fixture = _load("envelope_request.json")
    validate_e2a_envelope_contract(fixture)
    parsed = E2AEnvelope.from_dict(fixture)
    assert parsed.protocol_version == "1.0"
    assert parsed.request_id == "req-golden-1"
    assert parsed.traceparent.startswith("00-")
    assert parsed.provenance.source_protocol == "acp"
    assert parsed.params["prompt"][0]["text"] == "hello"
    validate_e2a_envelope_contract(parsed.to_dict())
    assert E2AEnvelope.from_dict(parsed.to_dict()).to_dict() == parsed.to_dict()


def test_golden_stream_response_validates_and_roundtrips() -> None:
    fixture = _load("response_stream.json")
    assert is_e2a_response_wire_dict(fixture)
    validate_e2a_response_contract(fixture)
    parsed = E2AResponse.from_dict(fixture)
    assert parsed.response_kind == "e2a.chunk"
    assert parsed.sequence == 1
    assert parsed.is_final is False
    assert parsed.body == {"delta": {"content": "hel"}}
    validate_e2a_response_contract(parsed.to_dict())
    assert E2AResponse.from_dict(parsed.to_dict()).to_dict() == parsed.to_dict()


def test_golden_acp_and_a2a_payloads_convert_to_envelopes() -> None:
    acp = _load("acp_session_prompt.json")
    envelope = envelope_from_acp_jsonrpc(
        acp["method"], acp["params"], jsonrpc_id=acp["id"], channel="acp"
    )
    assert envelope.provenance.source_protocol == "acp"
    assert envelope.jsonrpc_id == 7
    assert envelope.session_id == "sess-golden"
    envelope.request_id = "req-golden-acp"
    validate_e2a_envelope_contract(envelope.to_dict())

    a2a = _load("a2a_send_message.json")
    envelope = envelope_from_a2a_send_message(
        task_id=a2a["task_id"],
        context_id=a2a["context_id"],
        message_body=a2a["message_body"],
        metadata=a2a["metadata"],
        configuration=a2a["configuration"],
    )
    assert envelope.provenance.source_protocol == "a2a"
    assert envelope.task_id == "task-golden"
    assert envelope.a2a_metadata == {"trace": "t-golden"}
    assert envelope.expected_output_modes == ["text/plain"]
    envelope.request_id = "req-golden-a2a"
    validate_e2a_envelope_contract(envelope.to_dict())


def test_envelope_contract_rejects_missing_required_fields() -> None:
    base = _load("envelope_request.json")
    for field in ("protocol_version", "request_id", "method"):
        broken = copy.deepcopy(base)
        broken.pop(field)
        with pytest.raises(ValueError, match=field):
            validate_e2a_envelope_contract(broken)

    broken = copy.deepcopy(base)
    broken["method"] = "ext"
    with pytest.raises(ValueError, match="ext_method"):
        validate_e2a_envelope_contract(broken)
    broken["ext_method"] = "custom.op"
    validate_e2a_envelope_contract(broken)


@pytest.mark.parametrize(
    ("mutate", "error_match"),
    [
        (lambda d: d.update(protocol_version="2.0"), "unsupported protocol_version"),
        (lambda d: d.update(request_id="  "), "request_id"),
        (lambda d: d.update(params=["bad"]), "params must be an object"),
        (lambda d: d.update(provenance={"source_protocol": "unknown"}), "source_protocol"),
        (lambda d: d.update(traceparent="not-a-traceparent"), "traceparent"),
        (lambda d: d.update(traceparent="ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"), "traceparent"),
        (lambda d: d.update(traceparent="00-00000000000000000000000000000000-00f067aa0ba902b7-01"), "traceparent"),
        (lambda d: d.update(traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01"), "traceparent"),
        (lambda d: d.update(traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-02"), "traceparent"),
        (lambda d: d.update(params={"nan": float("nan")}), "JSON-serializable"),
    ],
)
def test_envelope_contract_rejects_boundary_violations(mutate, error_match: str) -> None:
    broken = copy.deepcopy(_load("envelope_request.json"))
    mutate(broken)
    with pytest.raises(ValueError, match=error_match):
        validate_e2a_envelope_contract(broken)


def test_envelope_contract_enforces_depth_and_size_limits() -> None:
    nested: dict = {}
    cursor = nested
    for _ in range(8):
        cursor["child"] = {}
        cursor = cursor["child"]
    broken = copy.deepcopy(_load("envelope_request.json"))
    broken["params"] = {"nested": nested}
    with pytest.raises(ValueError, match="max depth"):
        validate_e2a_envelope_contract(broken, max_depth=3)
    with pytest.raises(ValueError, match="max size"):
        validate_e2a_envelope_contract(broken, max_bytes=64)


def test_response_contract_rejects_unknown_kind_status_and_sequence() -> None:
    base = _load("response_stream.json")
    for mutate, error_match in [
        (lambda d: d.update(response_kind="unknown.kind"), "response_kind"),
        (lambda d: d.update(status="weird"), "status"),
        (lambda d: d.update(sequence=-1), "sequence"),
        (lambda d: d.update(protocol_version="9.9"), "protocol_version"),
    ]:
        broken = copy.deepcopy(base)
        mutate(broken)
        with pytest.raises(ValueError, match=error_match):
            validate_e2a_response_contract(broken)
