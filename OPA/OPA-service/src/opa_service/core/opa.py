"""Map internal Agent addresses and Profiles to OPA wire payloads and signing inputs."""
from copy import deepcopy
import hashlib
import re

import rfc8785

# The OPA transport version is independent of the inner message format ("2.0").
PROTOCOL_VERSION = "opa3"
FRAME_VERSION = 3
_SIGNATURE_PREFIX = PROTOCOL_VERSION.upper().encode("ascii") + b"-"
CONTROL_PREFIX = _SIGNATURE_PREFIX + b"CONTROL\n"
FRAME_PREFIX = _SIGNATURE_PREFIX + b"FRAME\n"


def profile_id(name):
    if re.fullmatch("[a-z][a-z0-9_-]{0,63}", name) and not name.startswith("reg_"):
        return name
    return "reg_" + hashlib.sha256(name.encode()).hexdigest()[:60]


class WireCodec:
    def __init__(self, service="jiuwen"):
        if not re.fullmatch("[a-z0-9-]+", service):
            raise ValueError("invalid service name")
        self.service = service
        # Immutable labels only. Never reuse directory routes or authorization.
        self.names = {}

    def remember(self, name):
        local = profile_id(name)
        if local.startswith("reg_"):
            self.names[local] = name
        return local

    def name(self, local):
        return self.names[local] if local.startswith("reg_") else local

    def address(self, internal):
        name, domain = internal.split("/", 1)[1].split("@")
        return f"{name}/{self.service}@{domain}"

    def encode(self, body):
        if "opa" in body:
            source = dict(body["from"], agent=self.address(body["from"]["agent"]))
            if "profile_id" in source:
                source["cardName"] = self.name(source.pop("profile_id"))
            message = dict(body, to=self.address(body["to"]))
            message["from"] = source
            message["cardName"] = self.name(message.pop("profile_id"))
            return message
        if "agent" in body and "ts" in body:
            return dict(body, agent=self.address(body["agent"]))
        return body

    def decode(self, body, sender, recipient):
        if "opa" in body:
            source = dict(body["from"], agent=sender)
            if "cardName" in source:
                source["profile_id"] = self.remember(source.pop("cardName"))
            result = dict(body, to=recipient)
            result["from"] = source
            result["profile_id"] = self.remember(result.pop("cardName"))
        else:
            result = dict(body, agent=sender)
        if self.encode(result) != body:
            raise PermissionError("unexpected message address")
        return result

    def payload(self, payload, parties=None):
        rpc = deepcopy(payload)

        def convert(body):
            return self.decode(body, *parties) if parties else self.encode(body)

        if rpc.get("method") in ("opa.send", "opa.event"):
            params = rpc["params"]
            params["message"] = convert(params["message"])
        elif rpc.get("method") == "opa.task.sync":
            params = rpc["params"]
            params["auth"] = convert(params["auth"])
        for entry in rpc.get("result", {}).get("messages", ()):
            entry["message"] = convert(entry["message"])
        return rpc

    def signing_input(self, body, header):
        if "opa" in body:
            purpose = b"MESSAGE"
        elif "ts" in body and "agent" in body:
            purpose = b"SYNC"
        elif body.get("conversation_state") == "closed" and body.get("type") == "receipt":
            purpose = b"CLOSE"
        else:
            return rfc8785.dumps(body)
        return _SIGNATURE_PREFIX + purpose + b"\n" + rfc8785.dumps(dict(self.encode(body), sig=header))
