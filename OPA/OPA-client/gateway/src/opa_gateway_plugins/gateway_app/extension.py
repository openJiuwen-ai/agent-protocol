"""Gateway application entry. Web identity never implies an E2A binding."""
import asyncio
import json
from pathlib import Path

from agent_gateway.extensions.sdk.application_plugin import ApplicationPluginExtension
from cryptography.fernet import Fernet


class OPAExtension(ApplicationPluginExtension):
    plugin_id = "opa"
    service = None
    channel = None
    monitor = None
    agent_client = None
    peer_factory = settings = None

    async def initialize(self, config):
        settings = self.settings if self.settings is not None else config.config.get("gateway", {}).get("opa", {})
        if not settings.get("enabled") or self.service is not None:
            return
        from opa_service.core.assembly import build_service
        from opa_gateway_plugins.gateway import OwnerWeb
        owners = settings["verified_owners"]
        if not owners or any(not uid or a not in settings["agents"] for uid, a in owners.items()):
            raise ValueError("invalid OPA owner mapping")
        cipher = Fernet(Path(settings["state_key_file"]).read_bytes().strip())
        audit = Path(settings["audit_key_file"]).read_bytes()
        if len(audit) < 32:
            raise ValueError("invalid OPA audit key")
        service = build_service(
            settings, host=self, peer_factory=self.peer_factory, encrypt=lambda x: cipher.encrypt(json.dumps(x).encode()),
            decrypt=lambda x: json.loads(cipher.decrypt(x)), audit_key=audit,
        )
        await service.start()
        self.service = service
        self.web = OwnerWeb(service, owners)

    def is_enabled(self):
        return self.service is not None and self.service.running

    def bind_web_channel(self, channel, services):
        if not self.is_enabled() or self.channel is not None:
            return
        self.agent_client = services.require_agent_client()
        self.web.register_web(channel)
        channel.on_connect(self.web.connected)
        channel.on_disconnect(self.web.disconnected)
        self.channel = channel
        self.monitor = asyncio.create_task(self._watch())

    async def _watch(self):
        while True:
            await asyncio.sleep(0.5)
            await self.web.flush()

    async def shutdown(self):
        if self.monitor:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
            self.monitor = None
        if self.service:
            self.web.peers.clear()
            await self.service.stop()
        self.channel = self.agent_client = self.service = None

    # No public trusted source/generation in the native dispatch context.
    # Never synthesize ready from Web login or start a secretary without isolation.
    async def run(self, context, request):
        raise PermissionError("verified E2A source and secretary isolation required")

    def authorize(self, context, target, content):
        return False

    async def close(self, agent, session):
        raise PermissionError("no bound secretary host")


def bind_direct(registry, plugin, settings):
    if not settings.get("enabled") or "peer_binding" not in settings:
        return
    from agent_gateway.extensions.sdk import peer as sdk
    from opa_gateway_plugins.collaboration import uses_work_plugin
    from opa_gateway_plugins.peer.transport import OpaPeerTransport
    from opa_gateway_plugins.peer.providers import DirectoryServices

    if ("peer_channel" in settings
            or settings.get("test_fixtures") or uses_work_plugin(settings)
            or settings.get("mode", "collaboration") != "collaboration"):
        raise ValueError("Direct OPA requires collaboration mode")
    name = settings["peer_binding"]
    plugin.peer_factory = lambda center: OpaPeerTransport(
        center, registry.bind_peer(plugin, name, "opa", DirectoryServices(center)), sdk)


async def register_extensions(registry):
    from agent_gateway.common.config import get_config

    # GatewayServices passes an empty registry config during normal startup.
    gateway = (registry.config.config or get_config() or {}).get("gateway", {})
    if gateway.get("opa_local_integration", {}).get("adapter") == "extensions_v2":
        if gateway.get("opa", {}).get("enabled"):
            raise ValueError("Select only one OPA application")
        from opa_gateway_plugins.native_gateway.application import NativeApplication
        settings = gateway["opa_local_integration"]
        plugin = NativeApplication(settings)
        if settings.get("enabled") and gateway.get("agent_client", {}).get("type") == "opa":
            from agent_gateway.enterprise.edition import is_enterprise
            from agent_gateway.agent_client_mode import AgentClientModeError
            if is_enterprise():
                raise AgentClientModeError("OPA fixed-target client requires a personal Gateway")
            registry.register_agent_server_client(plugin)
    else:
        plugin = OPAExtension()
        settings = plugin.settings = gateway.get("opa", {})
    bind_direct(registry, plugin, settings)
    registry.register_application_plugin(plugin)
    return [plugin]
