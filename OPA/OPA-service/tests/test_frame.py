"""Wire compatibility independent of the host Peer SDK."""
import pytest

from opa_service.core.frame import (
    parse_frame, party, prepare_frame, rpc_kind, serialize_frame, signing_input, validate_rpc,
)
from opa_service.core.opa import WireCodec


def test_signed_frame_round_trip_and_rpc_routing():
    rpc = {"jsonrpc": "2.0", "id": "1", "method": "opa.ping", "params": {"node": "a"}}
    frame = prepare_frame(rpc, sender=("alice", 1), recipient=("bob", 2), kid="test")
    signature = bytes(range(64))
    data = serialize_frame(frame, signature)
    decoded, raw = parse_frame(data)
    assert raw == signature
    assert signing_input(decoded) == signing_input(frame)
    assert party(decoded["from"]) == ("alice", 1)
    assert party(decoded["to"]) == ("bob", 2)
    assert rpc_kind(decoded["payload"]) == "request"
    validate_rpc(rpc, "request", codec=WireCodec(), sender="alice", recipient="bob", route="a")
    with pytest.raises(ValueError, match="wrong ingress"):
        validate_rpc(rpc, "request", codec=WireCodec(), sender="alice", recipient="bob", route="b")
    with pytest.raises(ValueError, match="Duplicate"):
        parse_frame(b'{"v":3,' + data[1:])
