"""Work deployment, isolation and persistence through the original OPARuntime."""
import secrets
from typing import get_args

import pytest

from fixture_service import Peer, settings, synthetic
from opa_gateway_plugins.collaboration.contracts import ToolName
from opa_gateway_plugins.collaboration.store import Store, client_state_dir
from opa_gateway_plugins.native_gateway.runtime import OPARuntime
from opa_tool_common.collaboration.extended import OWNER, RECEPTION


def test_client_tool_names_follow_work_roles():
    assert set(get_args(ToolName)) == OWNER | RECEPTION


def test_plain_deployments_keep_native_routing():
    assert not OPARuntime({}).work
    assert not OPARuntime(dict(mode="collaboration", adapter="extensions_v2", collaboration={})).work


@pytest.mark.parametrize("overrides", [
    {"contract_version": "retired"}, {"service_factory": "unexpected"},
    {"personal_web": "false"}, {"personal_web": True, "service_config": {}},
    {"personal_web": True, "contract_version": "unknown"},
    {"personal_web": True, "peer_binding": "direct"},
    {"personal_web": True, "mode": "legacy"}, {"personal_web": True, "adapter": "v1"},
    {"service_config": None}, {"service_config": {}, "web_account_login": True},
    {"service_config": {}, "owner": {}},
])
def test_incomplete_work_config_cannot_downgrade(overrides):
    config = dict(mode="collaboration", adapter="extensions_v2",
                  owner=dict(mode="authenticated", identity_mapping={"uid": "account"}))
    with pytest.raises(ValueError):
        OPARuntime({**config, **overrides})


@pytest.mark.asyncio
async def test_work_store_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("OPA_BINDING_KEY", secrets.token_hex(32))
    monkeypatch.setenv("OPA_BINDING_MODE", "e2a")
    config = settings(tmp_path, "hdsunlan", "sunlan-work")
    root = tmp_path / "sunlan-work"
    first = OPARuntime(config, Peer, synthetic)
    await first.configure(enqueue_message=None)
    assert first.work
    assert first.store.root == root / "opa-client"
    first.store.owner("session", "owner")
    first.store.reserve("call", "fingerprint", "waiting")
    upgraded = OPARuntime(settings(tmp_path, "hdsunlan", "sunlan-work"), Peer, synthetic)
    await upgraded.configure(enqueue_message=None)
    assert upgraded.work and upgraded.store.root == first.store.root
    with pytest.raises(PermissionError, match="principal changed"):
        upgraded.store.owner("session", "different-owner")
    with pytest.raises(PermissionError, match="unresolved"):
        upgraded.store.reserve("call", "fingerprint", "waiting")


def test_unmanaged_host_store_is_not_adopted_or_shadowed(tmp_path):
    previous = Store(tmp_path / "opa-client-backup")
    previous.owner("session", "original")
    with pytest.raises(ValueError, match="fresh state_directory"):
        client_state_dir(tmp_path)
    assert not (tmp_path / "opa-client").exists()
    previous.owner("session", "original")


def test_state_directory_may_not_redirect_to_another_profile(tmp_path):
    try:
        (tmp_path / "opa-client").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("host does not allow creating symlinks")
    with pytest.raises(ValueError, match="unsafe"):
        client_state_dir(tmp_path)
