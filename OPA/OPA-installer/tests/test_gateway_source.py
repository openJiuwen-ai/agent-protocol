"""Service branch selection, signed pins and isolation of the Worker SDK."""
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import build
import host_versions
import verify
from gateway_checkout import git
from gateway_source import DEFAULT_SOURCE, resolve_gateway
from prepare_gateway_checkout import prepare

GATEWAY = host_versions.MANIFEST["current"]["gateway"]
SDK = "6fe2da3698c08dc5301d15bdf2a1b6e98fd754a0"


def commit(root):
    git(root, "add", ".")
    git(root, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "gateway")
    return git(root, "rev-parse", "HEAD").decode().strip()


def test_explicit_branch_is_pinned_once_and_worker_is_independent(tmp_path, monkeypatch):
    assert DEFAULT_SOURCE == "https://gitcode.com/openJiuwen/agent-gateway.git"
    source, service = tmp_path / "upstream", tmp_path / "service"
    source.mkdir()
    git(source, "init", "-b", "main")
    (source / "README").touch()
    commit(source)
    with pytest.raises(subprocess.CalledProcessError):
        resolve_gateway(GATEWAY, source, True)
    git(source, "checkout", "-b", "feature/OAP")
    peer = source / "agent_gateway/extensions/sdk/peer.py"
    peer.parent.mkdir(parents=True)
    peer.touch()
    first = commit(source)
    git(source, "checkout", "main")
    pin = resolve_gateway(GATEWAY, source, True)
    assert pin["commit"] == first and pin["branch"] == "feature/OAP"
    assert "patch" not in pin and pin["worker_dependency"] == SDK

    monkeypatch.setattr(build, "collect", lambda *args: {})
    archive = tmp_path / "bundle.zip"
    hashes = build.build(archive, tmp_path, Ed25519PrivateKey.generate(), None, gateway_source=source, oap_branch=True)
    bundle = tmp_path / "bundle"
    with ZipFile(archive) as z:
        z.extractall(bundle)
        assert not any(name.startswith("patches/") for name in z.namelist())
    manifest = verify.verify(bundle, hashes["Publisher"])
    assert manifest["gateway"] == first and manifest["gateway_branch"] == "feature/OAP"
    assert manifest["worker_dependency"] == manifest["worker_gateway"] == SDK
    assert "gateway_patch" not in manifest

    git(source, "checkout", "feature/OAP")
    peer.write_text("# next revision")
    second = commit(source)
    prepare(service, str(source), pin)
    assert verify.check_gateway(service, manifest, bundle) == str(service.resolve())
    assert resolve_gateway(GATEWAY, source, True)["commit"] == second
    monkeypatch.setattr(host_versions, "CURRENT", host_versions.PAIRS["0.2.11"])
    with pytest.raises(ValueError, match="expected a supported gateway"):
        host_versions.check_host("gateway", service)
    latest = tmp_path / "fresh"
    prepare(latest, str(source), resolve_gateway(GATEWAY, source, True))
    with pytest.raises(ValueError, match="expected a supported gateway"):
        host_versions.check_host("gateway", latest)
    assert resolve_gateway(GATEWAY, root=latest) is GATEWAY
    assert resolve_gateway(GATEWAY, root=latest, use_branch=True)["commit"] == second
    monkeypatch.setattr(host_versions, "CURRENT", dict(host_versions.CURRENT, gateway=pin))
    with pytest.raises(ValueError, match="expected a supported gateway"):
        host_versions.check_host("gateway", latest)
    with pytest.raises(ValueError, match="Expected clean Gateway"):
        prepare(service, str(source), resolve_gateway(GATEWAY, source, True))
    assert git(service, "rev-parse", "HEAD").decode().strip() == first
    (service / "local").touch()
    with pytest.raises(ValueError, match="Expected clean Gateway"):
        verify.check_gateway(service, manifest, bundle)


def test_offline_source_receipt_and_opt_out(tmp_path, monkeypatch):
    monkeypatch.setenv("OPA_HOST_HOME", str(tmp_path))
    monkeypatch.delenv("OPA_ACCEPTANCE_HOME", raising=False)
    monkeypatch.delenv("OPA_SOURCE_GATEWAY_COMMIT", raising=False)
    pair = host_versions.PAIRS["0.2.11"]
    receipt = tmp_path / ".runtime/gateway-0.2.11.commit"
    receipt.parent.mkdir()
    receipt.write_text("a" * 40)
    assert host_versions.source_pair(pair) is pair
    receipt.with_name(f"gateway-0.2.11-{GATEWAY['revision']}.commit").write_text("a" * 40)
    selected = host_versions.source_pair(pair)["gateway"]
    assert selected["commit"] == "a" * 40 and selected["worker_dependency"] == SDK
    assert selected["revision"] == "a" * 9
    monkeypatch.setenv("OPA_SOURCE_GATEWAY_COMMIT", GATEWAY["commit"])
    assert host_versions.source_pair(pair) is pair
    assert resolve_gateway(GATEWAY, tmp_path, False) is GATEWAY
    monkeypatch.setattr(build, "collect", lambda *args: {})
    archive = tmp_path / "fallback.zip"
    build.build(archive, tmp_path, Ed25519PrivateKey.generate(), None, oap_branch=False)
    with ZipFile(archive) as z:
        manifest = json.loads(z.read("plugin.yaml"))
        assert manifest["gateway"] == GATEWAY["commit"] and manifest["gateway_branch"] == "feature/OAP"
        assert "gateway_patch" not in manifest
        assert manifest["worker_dependency"] == manifest["worker_gateway"] == SDK
