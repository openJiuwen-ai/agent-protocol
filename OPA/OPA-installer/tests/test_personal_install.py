"""Fresh native Web, personal Web installer routing and Windows offline payload checks."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import opa_layout
import install_archive
import prepare_web
import lifecycle


def native(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare_web, "check_host", lambda kind, path: None)
    frontend = tmp_path / prepare_web.FRONTEND
    frontend.mkdir(parents=True)
    return frontend / "dist"


def test_web_preparation_and_reuse(tmp_path, monkeypatch):
    dest = native(tmp_path, monkeypatch)
    calls = []
    def generate(root, output, commit):
        calls.append((root, commit))
        output.mkdir()
        (output / "index.html").write_text("ready")
    monkeypatch.setattr(prepare_web, "build", generate)
    prepare_web.prepare(tmp_path)
    prepare_web.prepare(tmp_path)
    assert (dest / "index.html").read_text() == "ready"
    assert calls == [(tmp_path.resolve(), prepare_web.CURRENT["jiuwenswarm"]["commit"])]


def test_web_does_not_publish_partial_assets(tmp_path, monkeypatch):
    dest = native(tmp_path, monkeypatch)
    monkeypatch.setattr(prepare_web, "build", lambda root, output, commit: output.mkdir())
    with pytest.raises(RuntimeError, match="index.html"):
        prepare_web.prepare(tmp_path)
    assert not dest.exists()
    dest.mkdir()
    (dest / "mine").write_text("keep")
    with pytest.raises(ValueError, match="Incomplete"):
        prepare_web.prepare(tmp_path)
    assert (dest / "mine").read_text() == "keep"


def test_web_build_isolated_without_existing_npm_install(tmp_path, monkeypatch):
    dest = native(tmp_path, monkeypatch)
    monkeypatch.setattr(prepare_web.shutil, "which", lambda name: name)
    calls = []
    def command(cmd, **kw):
        calls.append(cmd)
        if cmd[1] == "run":
            assert kw["cwd"] != dest.parent
            output = kw["cwd"] / "dist"
            output.mkdir(parents=True)
            (output / "index.html").write_text("fresh")
    monkeypatch.setattr(subprocess, "run", command)
    prepare_web.prepare(tmp_path)
    assert calls[1][-1] == prepare_web.CURRENT["jiuwenswarm"]["commit"]
    assert calls[2][1] == "ci" and calls[3][1:] == ["run", "build"]
    assert (dest / "index.html").read_text() == "fresh"


@pytest.mark.parametrize("only", [True, False])
def test_forward_verified_sdk_without_implicit_components(tmp_path, monkeypatch, only):
    from argparse import Namespace
    manifest = {"managed_launch": 1, "worker_dependency": "sdk-commit"}
    def sdk(root, pin):
        assert root == tmp_path and pin == manifest["worker_dependency"]
        return str(root)
    monkeypatch.setattr(lifecycle, "worker_gateway", sdk)
    args = Namespace(worker_gateway_root=tmp_path, personal_web=True, dependencies_only=only)
    flags, profile = install_archive.personal_options(args, manifest)
    assert flags == ([] if only else ["--personal-web", "--worker-gateway-root", str(tmp_path)])
    assert profile["worker_gateway_root"] == str(tmp_path)
    with pytest.raises(ValueError):
        install_archive.personal_options(args, {})
    args.personal_web = False
    with pytest.raises(ValueError):
        install_archive.personal_options(args, manifest)
    args.worker_gateway_root = None
    assert install_archive.personal_options(args, manifest) == ([], {})


def test_windows_quickjs_pinned_for_gateway_only():
    import tomllib
    deps = json.loads((ROOT / "dependencies.json").read_bytes())
    project = opa_layout.GATEWAY / "pyproject.toml"
    requirements = tomllib.loads(project.read_text("utf8"))["project"]["dependencies"]
    req, = [d for d in requirements if d.startswith("quickjs-ng==")]
    version = req.split("==")[1]
    wheel = f"quickjs_ng-{version}-cp310-abi3-win_amd64.whl"
    assert f"{req} --hash=sha256:{deps[wheel]}" in (ROOT / "requirements.txt").read_text()
