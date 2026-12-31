"""Adapt the OPA frame contract to Gateway Peer SDK envelopes and messages."""
from opa_service.core.frame import (
    parse_frame, party, prepare_frame, rpc_kind, serialize_frame, signing_input, validate_rpc,
)
from opa_service.core.opa import WireCodec


class OpaCodec:
    replay_window = 121

    def __init__(self, sdk, scope):
        if scope.wire != "legacy-frame-v3":
            raise ValueError("Unsupported OPA wire profile")
        self.sdk = sdk
        self.codec = WireCodec()

    def envelope(self, frame, signature):
        return self.sdk.PeerEnvelope(party(frame["from"]), party(frame["to"]), frame["sig"]["kid"],
                                     frame["frameId"], signing_input(frame), signature, frame)

    def prepare(self, actor, remote, message):
        rpc = message.body
        if rpc.get("id") != message.request_id or rpc.get("jsonrpc") != "2.0":
            raise ValueError("Inconsistent RPC")
        self.check_rpc(rpc, actor, remote, message.kind)
        frame = prepare_frame(rpc, sender=(actor.name, actor.version),
                              recipient=(remote.name, remote.version), kid=actor.kid)
        return self.envelope(frame, b"")

    def seal(self, envelope, signature):
        return serialize_frame(envelope.body, signature)

    def inspect(self, data):
        return self.envelope(*parse_frame(data))

    def check_rpc(self, rpc, sender, local, kind):
        validate_rpc(rpc, kind, codec=self.codec, sender=sender.subject,
                     recipient=local.subject, route=sender.route)

    def decode_verified(self, env, sender, local):
        rpc = env.body["payload"]
        kind = rpc_kind(rpc)
        self.check_rpc(rpc, sender, local, kind)
        return self.sdk.PeerMessage(kind, rpc.get("id"), rpc)
