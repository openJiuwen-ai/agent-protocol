"""Session grants. Use private files locally, signed E2A envelopes for separate hosts."""
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path


def split_deployment():
    mode = os.environ.get("OPA_BINDING_MODE", "local")
    if mode not in ("local", "e2a"):
        raise ValueError("invalid OPA_BINDING_MODE")
    return mode == "e2a"


def digest(*values):
    return sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class BaseBindings:
    def __init__(self):
        self.remote = split_deployment()
        self.key = os.environ["OPA_BINDING_KEY"].encode()
        if len(self.key) < 32:
            raise ValueError("invalid OPA binding key")
        if self.remote:
            return
        self.root = Path(os.environ["OPA_BINDING_DIR"])
        if not self.root.is_absolute() or self.root.is_symlink():
            raise ValueError("invalid local OPA binding configuration")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.stat().st_mode & 0o077:
            raise PermissionError("OPA_BINDING_DIR must be private")

    def _path(self, sid):
        return self.root / (digest(sid) + ".grant")

    def _mac(self, body):
        return hmac.digest(self.key, json.dumps(body, sort_keys=True).encode(), "sha256").hex()

    @staticmethod
    def _request(params):
        # Sign inputs to the turn, including the exact native interrupt answers.
        fields = ("source", "query", "answers", "request_id", "interrupt_id", "plugin_names")
        return digest({k: params[k] for k in fields if k in params})

    def review_tag(self, sid, fingerprint, action):
        return self._mac(["review", sid, fingerprint, action])

    def _tool_path(self, sid, rid, call_id):
        return self.root / f"{digest(sid, rid)}.{digest(call_id)}.tool"
