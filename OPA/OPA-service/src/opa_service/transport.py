"""Adapt the OPA peer library to the service's delivery interface."""

from dataclasses import dataclass
import ssl

from opa_service.communication import OPATransportConfig, WebSocketOPATransport
from opa_service.communication import Route as PeerRoute
from opa_service.communication.errors import NotHere, Undelivered

from .relay import RelayTransport

DEFAULT_WAIT_MS = 15000
PEER_PATH = "/opa/peer"

__all__ = ["DEFAULT_WAIT_MS", "PEER_PATH", "NotHere", "OPATransport", "PeerRoute", "Undelivered"]


@dataclass(frozen=True)
class RelayConfig(OPATransportConfig):
    relay_url: str = ""


class OPATransport:
    def __init__(self, *, config, handler):
        self.relay = (RelayTransport(config=config, handler=handler, url=config.relay_url)
                      if isinstance(config, RelayConfig) else None)
        self._peer = self.relay or WebSocketOPATransport(config=config, handler=handler)

    async def deliver(self, msg, route, wait_ms=DEFAULT_WAIT_MS):
        return await self._peer.deliver(message=msg, route=route, wait_ms=wait_ms)

    async def watch_task_sync(self, *, local_agent, task, route):
        await self._peer.watch_task_sync(local_agent=local_agent, task=task, route=route)

    async def unwatch_task_sync(self, *, local_agent, task, peer_node):
        await self._peer.unwatch_task_sync(local_agent=local_agent, task=task, peer_node=peer_node)

    async def start(self):
        await self._peer.start()

    async def close(self):
        await self._peer.stop()


def transport_config(node, send):
    """Build transport configuration from the Gateway's OPA send settings."""
    if send.get("relay_url"):
        return RelayConfig(
            node=node, relay_url=send["relay_url"], listen_enabled=False,
            client_tls=ssl.create_default_context(cafile=send.get("relay_ca_file")),
            poll_interval_s=3.0, poll_max_interval_s=30.0,
        )
    listener = send.get("peer_listener")
    client_tls = ssl.create_default_context(cafile=send.get("peer_ca_file"))
    client_cert, client_key = send.get("peer_cert_file"), send.get("peer_key_file")
    if bool(client_cert) != bool(client_key):
        raise ValueError("peer_cert_file and peer_key_file must be configured together")
    if client_cert:
        client_tls.load_cert_chain(client_cert, client_key)
    server_tls = None
    if listener:
        server_tls = ssl.create_default_context(
            ssl.Purpose.CLIENT_AUTH, cafile=listener.get("ca_file") or send.get("peer_ca_file")
        )
        server_tls.verify_mode = ssl.CERT_REQUIRED
        server_tls.load_cert_chain(listener["cert_file"], listener["key_file"])
    return OPATransportConfig(
        node=node,
        client_tls=client_tls,
        server_tls=server_tls,
        listen_enabled=bool(listener),
        host=listener.get("host", "127.0.0.1") if listener else "127.0.0.1",
        port=listener["port"] if listener else 0,
        max_message_bytes=4 * 1024 * 1024,
        poll_interval_s=3.0,
        poll_max_interval_s=30.0,
    )
