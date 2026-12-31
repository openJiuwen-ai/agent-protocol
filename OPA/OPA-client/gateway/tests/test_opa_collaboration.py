"""Verify both OPA entry points through Gateway's normal discovery paths."""
import logging
import secrets
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_gateway.extensions import manager
from agent_gateway.extensions.registry import ExtensionRegistry
from agent_gateway.extensions_v2.config import load_gateway_config
from agent_gateway.extensions_v2.runtime import GatewayRuntime
from opa_gateway_plugins.collaboration.core_adapter import CoreAdapter
from opa_gateway_plugins.native_gateway.runtime import OPARuntime
from opa_gateway_plugins.native_gateway.application import NativeApplication
from opa_gateway_plugins.native_gateway.events import SecretaryEvents


def reject(*args, **kwargs):
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_packaged_opa(enabled, tmp_path, monkeypatch):
    client = Path(__file__).resolve().parents[2]
    root = client / "gateway/examples"
    plugins = tmp_path / "extensions"
    if enabled:
        source = client / "gateway/src/opa_gateway_plugins"
        shutil.copytree(source / "gateway_app", plugins / "applications/opa")
        shutil.copytree(source / "gateway_v2", plugins / "packages/gateway.opa/0.1.0")
    config = yaml.safe_load((root / "gateway-work.yaml").read_text("utf-8"))
    config["extensions"].update(enabled=["OPA"], include_package_extensions=False,
                                extension_dirs=str(plugins / "applications"),
                                install_dir=str(plugins / "packages"),
                                data_dir=str(tmp_path / "data"))
    config["extensions"]["gateway"]["data_dir"] = str(tmp_path / "runtime")
    settings = config["gateway"]["opa_local_integration"]
    settings["service_config"]["state_directory"] = str(tmp_path / "state")
    settings.update(policy_file=str(client / "tests/collaboration/fixtures/secretary-phase2.yaml"),
                    service_factory=CoreAdapter.__module__ + ":CoreAdapter",
                    verify_isolation=__name__ + ":reject")
    if not enabled:
        config.pop("gateway")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPA_BINDING_KEY", secrets.token_hex(32))
    monkeypatch.setenv("OPA_BINDING_MODE", "e2a")
    monkeypatch.setattr("agent_gateway.common.config.get_config", lambda: config)
    monkeypatch.setattr(manager, "get_config", lambda: config)
    monkeypatch.setattr(manager, "get_application_plugins_dir", lambda: tmp_path / "apps")
    registry = ExtensionRegistry(None, {}, logging.getLogger("opa"), callback_framework_factory=reject)
    extensions = manager.ExtensionManager(registry)
    runtime = GatewayRuntime(channel=SimpleNamespace(), config=load_gateway_config(config))
    try:
        await extensions.load_all_extensions()
        await runtime.start()
        app = registry.get_application_plugin("opa")
        handlers = runtime.published_handlers("gateway.opa")
        if not enabled:
            assert app is None and not handlers
            return
        assert isinstance(app, NativeApplication)
        assert registry.get_agent_server_client_extension() is app
        assert type(app.runtime) is OPARuntime and app.runtime.work
        assert "contract_version" not in app.runtime.config
        assert app.runtime.factory is CoreAdapter
        assert len(set(handlers)) == 3
    finally:
        await runtime.shutdown()
        await extensions.shutdown_all_extensions()
        await registry.aclose()


@pytest.mark.asyncio
async def test_secretary_write_protection():
    handler = SecretaryEvents()
    req = SimpleNamespace(entry="ws_frame", method="chat.send", params={}, session_id="opa-secretary-test")
    event = SimpleNamespace(event_input=req)
    forward = AsyncMock(return_value="forward")
    denied = await handler.request(event, None, forward)
    assert denied.route == "deny"
    forward.assert_not_awaited()
    req.session_id = "ordinary"
    assert await handler.request(event, None, forward) == "forward"


def test_opa_peer_providers_use_gateway_sdk():
    from agent_gateway.extensions.sdk.peer import PeerProvider
    from opa_gateway_plugins.gateway_opa.extension import create_peer_extension

    providers = create_peer_extension()
    assert all(isinstance(entry, PeerProvider) for entry in providers)
    assert {(entry.kind, entry.name) for entry in providers} == {
        ("protocol", "opa"), ("identity", "opa-session"), ("presence", "opa-registry"),
        ("resolver", "opa-with-node-map"), ("key_resolver", "opa-registry"),
        ("signer", "ed25519-local"), ("verifier", "ed25519"),
    }


def test_local_web_login_requires_bound_browser(monkeypatch):
    from hashlib import sha256
    from opa_gateway_plugins.web_owner_extension import authenticate

    origin = "http://127.0.0.1:8765"
    token = secrets.token_hex(32)
    monkeypatch.setenv("OPA_LOCAL_ACCOUNT", "alice")
    monkeypatch.setenv("OPA_LOCAL_ORIGIN", origin)
    monkeypatch.setenv("OPA_LOCAL_DIGEST", sha256(token.encode()).hexdigest())
    headers = dict(cookie=f"opa_local={token}", origin=origin)
    request = dict(path="/ws", headers=headers, remote="127.0.0.1:4321", channel="web")
    result = authenticate(**request)
    assert result.success and result.user_id == "alice"
    for change in (dict(remote="192.0.2.10:4321"), dict(channel="tui"),
                   dict(headers=dict(headers, origin="https://other.invalid")),
                   dict(headers=dict(headers, cookie="opa_local=invalid"))):
        assert not authenticate(**(request | change)).success
