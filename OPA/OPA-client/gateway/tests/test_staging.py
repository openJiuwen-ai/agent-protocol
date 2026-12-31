"""Load the staged V2 package through the selected Gateway, without any user profile."""
from pathlib import Path
import sys

import agent_gateway
from agent_gateway.extensions_v2.loader import load_gateway_packages, release_package_modules
from agent_gateway.extensions_v2.models import (
    EVENT_GATEWAY_DISCONNECT, EVENT_GATEWAY_REQUEST, EVENT_GATEWAY_RESPONSE,
)
from opa_gateway_plugins import native_gateway

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "OPA-installer/scripts"))
from install_gateway_extensions import stage


def test_staged_package_and_application(tmp_path):
    host = Path(agent_gateway.__file__).resolve().parents[1]
    plugins = Path(native_gateway.__file__).resolve().parents[1]
    peer = (host / "agent_gateway/extensions/sdk/peer.py").is_file()
    output = stage(host, tmp_path / "extensions", with_peer=peer)
    expected = [("opa", "gateway_app")]
    if peer:
        expected.append(("opa_protocol", "gateway_opa"))
    else:
        assert not (output / "applications/opa_protocol").exists()
    for target, source in expected:
        for name in ("extension.py", "extension.yaml"):
            assert (output / "applications" / target / name).read_bytes() == (plugins / source / name).read_bytes()
    package, = load_gateway_packages(output / "packages")
    try:
        assert package.package_id == "gateway.opa"
        assert {h.event_type for h in package.handlers} == {
            EVENT_GATEWAY_DISCONNECT, EVENT_GATEWAY_REQUEST, EVENT_GATEWAY_RESPONSE,
        }
    finally:
        release_package_modules(package)
