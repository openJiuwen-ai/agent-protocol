import json
from pathlib import Path
import sys
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[2]
CA = ROOT / "OPA-center/deploy/opa-ioa-ca.crt"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "quickstart"))
    import opa_config
    monkeypatch.setattr(opa_config, "CONFIG", tmp_path)
    return opa_config


def test_export_only_pinned_certificate(config, tmp_path):
    archive = tmp_path / "test.zip"
    output = tmp_path / "ca.crt"
    with ZipFile(archive, "w") as package:
        package.write(CA, "config/trust/opa-ioa-ca.crt")
    config.export_ca(archive, output)
    assert output.read_text() == CA.read_text()
    with pytest.raises(FileExistsError):
        config.export_ca(archive, output)
    with ZipFile(archive, "w") as package:
        package.writestr("config/trust/opa-ioa-ca.crt", "-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----")
    with pytest.raises(ValueError, match="fingerprint"):
        config.export_ca(archive, tmp_path / "bad.crt")
    assert not (tmp_path / "bad.crt").exists()


def test_server(config, tmp_path):
    assert config.server_config() is None
    path = tmp_path / "server.json"
    path.write_bytes((ROOT / "quickstart/config/server.example.json").read_bytes())
    assert config.server_config()[1] is None
    data = dict(organization="example.org", organization_center_url="https://center.example.org:9000/center",
                relay_url="wss://relay.example.org:9001/relay")
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="ca_file"):
        config.server_config()
    (tmp_path / "ca.crt").write_bytes(CA.read_bytes())
    path.write_text(json.dumps(dict(data, ca_file="ca.crt")))
    gateway = tmp_path / "instance/gateway"
    (gateway / "resources/trust").mkdir(parents=True)
    settings = gateway / "settings.json"
    settings.write_text(json.dumps({"gateway": {"opa_local_integration": {"send": {}, "accounts": {}}}}))
    config.configure_server(tmp_path, config.server_config())
    app = json.loads(settings.read_bytes())["gateway"]["opa_local_integration"]
    assert app["organization"] == data["organization"] and not app["accounts"]
    assert app["organization_center_url"] == data["organization_center_url"]
    assert app["send"]["relay_url"] == data["relay_url"]
    assert (gateway / "resources/trust/opa-ioa-ca.crt").read_text() == CA.read_text()
    path.write_text(json.dumps(dict(data, relay_url="ws://relay.example.org")))
    with pytest.raises(ValueError, match="wss"):
        config.server_config()


def test_model(config, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "OPA-installer"))
    import lifecycle
    assert config.model_config() is None
    path = tmp_path / "model.json"
    data = dict(MODEL_PROVIDER="OpenAI", MODEL_NAME="test", API_BASE="https://model.example/v1", API_KEY="test-secret")
    path.write_text(json.dumps(data))
    env = {}
    lifecycle.configure_model(tmp_path, env, config.model_config())
    assert env["API_KEY"] == data["API_KEY"]
    assert data["API_KEY"] not in (tmp_path / "data/config/.env").read_text()
    path.write_text(json.dumps(dict(data, PYTHONPATH="unwanted")))
    with pytest.raises(ValueError):
        config.model_config()
