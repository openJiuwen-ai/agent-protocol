"""Lifecycle supplied by the Gateway application SDK. V2 owns Web routing."""
import asyncio
import logging

from agent_gateway.extensions.sdk.agent_server_client import AgentServerClientExtension
from agent_gateway.extensions.sdk.application_plugin import ApplicationPluginExtension

from .client import OwnerClient
from .runtime import OPARuntime

log = logging.getLogger(__name__)


class NativeApplication(ApplicationPluginExtension, AgentServerClientExtension):
    plugin_id = "opa"
    peer_factory = None
    runtime = channel = startup = None

    def __init__(self, settings):
        self.settings = settings
        self.client = OwnerClient(self)

    def get_client(self):
        return self.client

    async def initialize(self, config):
        if self.settings.get("enabled") and not self.runtime:
            runtime = OPARuntime(self.settings, peer_factory=self.peer_factory)
            await runtime.configure(enqueue_message=self.notify)
            self.runtime = runtime

    def is_enabled(self):
        return bool(self.startup and self.startup.done() and not self.startup.cancelled()
                    and self.startup.exception() is None)

    @property
    def secretary_view(self):
        return self.runtime.view if self.is_enabled() else None

    def bind_web_channel(self, channel, services):
        if not self.runtime or self.channel is not None:
            return
        client = services.require_agent_client()
        work = self.runtime.work
        if work and client is not self.client:
            raise RuntimeError("Work requires gateway.agent_client.type=opa")
        self.runtime.bind_client(client.raw if client is self.client else client)
        self.channel = channel
        self.runtime.register_web(channel if work else self)
        self.startup = asyncio.create_task(self.start())

    async def start(self):
        try:
            await self.runtime.start()
        except Exception:
            log.exception("OPA transport startup failed")
            raise

    def register_method(self, *args, **kwargs):
        self.channel.register_method(*args, **kwargs)

    async def send_response(self, *args, **kwargs):
        await self.channel.send_response(*args, **kwargs)

    async def send_verified_user_event(self, uid, event, payload):
        for peer in tuple(self.channel.clients):
            if uid and getattr(peer, "verified_user_id", None) == uid and not getattr(peer, "closed", False):
                await self.channel.send_event(peer, event, payload)

    async def notify(self, message):
        if message.channel_id == "web":
            await self.send_verified_user_event(message.user_id, "opa.task.changed",
                                                {"session_id": message.session_id})

    async def shutdown(self):
        if self.startup:
            self.startup.cancel()
            await asyncio.gather(self.startup, return_exceptions=True)
            self.startup = None
        if self.runtime:
            await self.runtime.close()
        self.runtime = self.channel = None
