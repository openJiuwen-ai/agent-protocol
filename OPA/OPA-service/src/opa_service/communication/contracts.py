"""Protocol-independent contracts. Business state belongs to the Service."""

import math
import ssl
from dataclasses import dataclass, field
from typing import Protocol

VERSION = "1.0"
METHODS = frozenset({"opa.ping", "opa.deliver", "opa.task.sync", "opa.file.get"})


def positive_timeout(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be positive and finite")
    return float(value)


def wait_window(value):
    if type(value) is not int or not 0 <= value <= 30000:
        raise ValueError("wait_ms must be an integer between 0 and 30000")
    return value


@dataclass(frozen=True)
class Route:
    node: str
    endpoint: str | None = None
    tls_fingerprint: str | None = None


@dataclass(frozen=True)
class PeerContext:
    node: str
    via: str
    request_id: str | None = None
    tls_fingerprint: str | None = None


@dataclass(frozen=True)
class OPATransportConfig:
    node: str
    client_tls: ssl.SSLContext = field(repr=False)
    server_tls: ssl.SSLContext | None = field(default=None, repr=False)
    listen_enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 0
    peer_path: str = "/opa/peer"
    connect_timeout_s: float = 5.0
    rpc_grace_s: float = 15.0
    rpc_timeout_s: float = 15.0
    max_inflight: int = 32
    max_message_bytes: int = 1_048_576
    max_file_response_bytes: int = 6_000_000
    poll_interval_s: float = 0.1
    poll_max_interval_s: float = 3.0
    peer_idle_s: float = 300.0
    ping_interval_s: float = 30.0

    def __post_init__(self):
        for value in (self.connect_timeout_s, self.rpc_grace_s, self.rpc_timeout_s,
                      self.poll_interval_s, self.poll_max_interval_s, self.peer_idle_s,
                      self.ping_interval_s):
            positive_timeout(value)
        if not self.node or type(self.max_inflight) is not int or self.max_inflight < 1:
            raise ValueError("node and positive max_inflight required")
        if any(type(v) is not int or v < 1 for v in
               (self.max_message_bytes, self.max_file_response_bytes)):
            raise ValueError("positive message size limits required")
        if self.client_tls.verify_mode != ssl.CERT_REQUIRED or not self.client_tls.check_hostname:
            raise ValueError("client TLS must verify certificates and hostnames")
        if self.listen_enabled and (self.server_tls is None
                                     or self.server_tls.verify_mode != ssl.CERT_REQUIRED):
            raise ValueError("listener requires mutual TLS (CERT_REQUIRED)")


class OPATransportHandler(Protocol):
    async def authenticate_peer(self, *, tls_fingerprint: str) -> str: ...

    async def on_incoming(self, *, source: PeerContext, message: dict,
                          wait_ms: int, mode: str = "deliver") -> dict: ...

    async def handle_task_sync(self, *, peer_node: str, task: dict, after_seq: int) -> dict: ...

    async def handle_file_get(self, *, peer_node: str, ref: str) -> dict: ...

    async def get_sync_progress(self, *, local_agent: str, task: dict, peer_node: str) -> dict: ...

    async def apply_sync_page(self, *, local_agent: str, task: dict,
                              peer_node: str, page: dict) -> dict: ...
