"""OPA canonical frame v3. Domain separators and signature headers are wire constants."""
import base64
import json
import time
from uuid import uuid4

import rfc8785

from .opa import FRAME_PREFIX, FRAME_VERSION
from .protocol import epoch, timestamp, validate


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def party(header):
    if (set(header) != {"agent", "bindingVersion"} or type(header["bindingVersion"]) is not int
            or not isinstance(header["agent"], str)):
        raise ValueError("Invalid party")
    return header["agent"], header["bindingVersion"]


def prepare_frame(rpc, *, sender, recipient, kid):
    return {"v": FRAME_VERSION, "frameId": str(uuid4()), "issuedAt": timestamp(time.time()),
            "from": dict(agent=sender[0], bindingVersion=sender[1]),
            "to": dict(agent=recipient[0], bindingVersion=recipient[1]),
            "sig": dict(alg="EdDSA", kid=kid), "payload": rpc}


def signing_input(frame):
    return FRAME_PREFIX + rfc8785.dumps(frame)


def serialize_frame(frame, signature):
    value = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    return rfc8785.dumps(dict(frame, sig=dict(frame["sig"], value=value)))


def parse_frame(data):
    frame = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
    if (not isinstance(frame, dict) or set(frame) != {"v", "frameId", "issuedAt", "from", "to", "payload", "sig"}
            or type(frame["v"]) is not int or frame["v"] != FRAME_VERSION
            or not -5 <= time.time() - epoch(frame["issuedAt"]) <= 60
            or not isinstance(frame["frameId"], str) or not 1 <= len(frame["frameId"]) <= 128):
        raise ValueError("Invalid or expired OPA frame")
    validate("OPA3Frame", frame)
    validate("RegistrySignature", frame["sig"])
    signature = base64.urlsafe_b64decode(frame["sig"].pop("value") + "==")
    return frame, signature


def validate_rpc(rpc, kind, *, codec, sender, recipient, route):
    if kind != "event" and type(rpc.get("id")) not in (int, str):
        raise ValueError("Invalid correlation")
    if kind == "response":
        if not any(set(rpc) == {"jsonrpc", "id", k} and isinstance(rpc[k], dict) for k in ("result", "error")):
            raise ValueError("Invalid response")
        return
    fields = {"jsonrpc", "method", "params"}
    if kind == "request":
        fields.add("id")
    method, params = rpc["method"], rpc["params"]
    if set(rpc) != fields or (method == "opa.event") != (kind == "event"):
        raise ValueError("Invalid request or event")
    if method in ("opa.send", "opa.event"):
        msg = params["message"]
        if msg["from"]["agent"] != codec.address(sender) or msg["to"] != codec.address(recipient):
            raise PermissionError("Message identity mismatch")
        if (msg["kind"] in ("request", "close")) != (method == "opa.send"):
            raise ValueError("Wrong OPA method")
    elif method == "opa.task.sync":
        if params["auth"]["agent"] != codec.address(sender):
            raise PermissionError("Sync identity mismatch")
    elif method != "opa.ping" or params.get("node") != route:
        raise ValueError("Unknown RPC or wrong ingress")


def rpc_kind(rpc):
    if not isinstance(rpc, dict) or rpc.get("jsonrpc") != "2.0":
        raise ValueError("Invalid RPC")
    return "response" if "method" not in rpc else "request" if "id" in rpc else "event"
