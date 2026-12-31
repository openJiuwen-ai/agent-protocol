"""Check both pinned pairs and reject mixed host checkouts."""
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import host_versions


def test_published_versions():
    manifest = json.loads(Path(host_versions.__file__).with_suffix(".json").read_text("utf-8"))
    assert set(host_versions.PAIRS) == {"0.2.11"}
    assert manifest["history"][0]["jiuwenswarm"]["version"] == "0.2.9"
    gateway = host_versions.PAIRS["0.2.11"]["gateway"]
    assert gateway["commit"] == "b2cdbd12173a3ca86b216eb4ca23419257a10e05"
    assert gateway["branch"] == "feature/OAP" and not gateway["use_oap_branch"]
    assert "patch_base" not in gateway and "patch" not in gateway
    assert gateway["worker_dependency"] == "6fe2da3698c08dc5301d15bdf2a1b6e98fd754a0"
    assert gateway["revision"] == gateway["commit"][:9]
    assert host_versions.PAIRS["0.2.11"]["jiuwenswarm"]["commit"] == "c9c4335ee3bc6dc77a9c47b54a859587958bdf23"
    assert not list(Path(host_versions.__file__).parents[1].rglob("*.patch"))
    assert host_versions.gateway_pair(manifest["history"][0]["gateway"]["commit"]) is None


@pytest.mark.parametrize("wrong", [None, "gateway", "jiuwenswarm", "both", "dirty", "release", "dependency", "name"])
@pytest.mark.parametrize("version", ["0.2.11"])
def test_paired_checkout_validation(tmp_path, wrong, version):
    pair = host_versions.PAIRS[version]
    native = tmp_path / "jiuwenswarm"
    native.mkdir()
    gateway = tmp_path / "gateway"
    gateway.mkdir()
    gateway_version = pair["gateway"]["version"]
    release = "0.0.0" if wrong == "release" else gateway_version
    name = "openjiuwen-agent-gateway"
    commit = pair["gateway"]["worker_dependency"]
    dep = "0" * 40 if wrong == "dependency" else commit
    metadata = (f'[project]\nversion="0.2.10"\ndependencies=["{name} @ git+https://example.test/g.git@{dep}"]\n'
                f'[tool.uv.sources]\n{name}={{git="https://example.test/g.git",rev="{commit}"}}')
    (native / "pyproject.toml").write_text(metadata, encoding="utf-8")
    name = "other-gateway" if wrong == "name" else pair["gateway"].get("package", name)
    (gateway / "pyproject.toml").write_text(
        f'[project]\nname="{name}"\nversion="{release}"\n', encoding="utf-8")

    def git(args, **kwargs):
        root = Path(args[2])
        if args[3] == "diff":
            assert root.name == "jiuwenswarm" or version == "0.2.11"
            return subprocess.CompletedProcess(args, int(wrong == "dirty"))
        revision = pair[root.name]["commit"]
        if wrong in (root.name, "both"):
            revision = "0" * 40
        return subprocess.CompletedProcess(args, 0, f"{root}\n{revision}\n")

    with patch.object(subprocess, "run", side_effect=git), patch("gateway_checkout.verify_gateway"):
        roots = tmp_path / "gateway", tmp_path / "jiuwenswarm"
        if wrong:
            pattern = {"dirty": "unmodified", "dependency": "must pin", "release": "Unexpected", "name": "Unexpected"}
            with pytest.raises(ValueError, match=pattern.get(wrong, "expected")):
                host_versions.check_pair(*roots, pair=pair)
        else:
            host_versions.check_pair(*roots, pair=pair)


def test_git_source_must_match_requirement(tmp_path):
    pair = host_versions.PAIRS["0.2.11"]
    commit = pair["gateway"]["worker_dependency"]
    name = "openjiuwen-agent-gateway"
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion="0.2.10"\ndependencies=["{name} @ git+https://example.test/g.git@{commit}"]\n'
        f'[tool.uv.sources]\n{name}={{git="https://example.test/g.git",rev="other"}}', encoding="utf-8")
    with patch.object(host_versions, "check_host"), pytest.raises(ValueError, match="must pin"):
        host_versions.check_pair(tmp_path, tmp_path, pair=pair)
