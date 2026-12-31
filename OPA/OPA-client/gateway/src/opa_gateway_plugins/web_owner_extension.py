"""Loopback-only browser authentication for the native two-instance acceptance."""
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
import os

from agent_gateway.extensions.auth.credential_authenticator import AuthResult
from opa_gateway_plugins.collaboration import uses_work_plugin
from opa_gateway_plugins.native_gateway.application import NativeApplication


def authenticate(*, path, headers, remote, channel):
    cookies = SimpleCookie()
    try:
        cookies.load(headers.get("cookie", ""))
    except CookieError:
        return AuthResult(False)
    token = cookies.get("opa_local")
    if (channel != "web" or not remote.startswith("127.0.0.1:") or not token
            or headers.get("origin") != os.environ["OPA_LOCAL_ORIGIN"]
            or not hmac.compare_digest(hashlib.sha256(token.value.encode()).hexdigest(),
                                       os.environ["OPA_LOCAL_DIGEST"])):
        return AuthResult(False)
    account = os.environ["OPA_LOCAL_ACCOUNT"]
    return AuthResult(True, user_id=account, extensions={"connection_user_id": account})


class LocalOwner(NativeApplication):
    async def initialize(self, config):
        if uses_work_plugin(self.settings) and self.settings.get("personal_web"):
            from opa_gateway_plugins.native_gateway.personal_login import PersonalLogin
            if not self.runtime:
                self.runtime = PersonalLogin(self.settings, os.environ["OPA_LOCAL_ACCOUNT"])
        elif self.settings.get("web_account_login"):
            from opa_gateway_plugins.native_gateway.web_login import WebLogin
            if not self.runtime:
                self.runtime = WebLogin(self.settings, os.environ["OPA_LOCAL_ACCOUNT"])
        else:
            await super().initialize(config)

    def bind_web_channel(self, channel, services):
        if not self.channel:
            if getattr(channel, "_handshake_auth", None) is not None:
                raise RuntimeError("Cannot replace an existing Web authentication provider")
            channel.set_handshake_auth(authenticate)
        super().bind_web_channel(channel, services)
        if getattr(self.runtime, "registry_transport", None) and not getattr(self, "_recovery", False):
            from opa_gateway_plugins.native_gateway.recovery import register_recovery
            register_recovery(channel, self.runtime, os.environ["OPA_LOCAL_ACCOUNT"])
            self._recovery = True


async def register_extensions(registry):
    from agent_gateway.common.config import get_config
    from agent_gateway.enterprise.edition import is_enterprise

    gateway = (registry.config.config or get_config())["gateway"]
    config = gateway["opa_local_integration"]
    dynamic = config.get("web_account_login") is True
    local = os.environ["OPA_LOCAL_ACCOUNT"]
    if (is_enterprise() or not config["enabled"] or config["mode"] != "collaboration"
            or gateway["agent_client"]["type"] != "opa" or config["adapter"] != "extensions_v2"
            or list(config["managed_bindings"]) != ([] if dynamic else [local])
            or dynamic and (config["owner"].get("local_user") != local or "peer_binding" in config)):
        raise RuntimeError("Local owner requires a personal single-account collaboration Gateway")
    plugin = LocalOwner(config)
    if "peer_binding" in config:
        from opa_gateway_plugins.gateway_app.extension import bind_direct
        bind_direct(registry, plugin, config)
    registry.register_agent_server_client(plugin)
    registry.register_application_plugin(plugin)
    return [plugin]
