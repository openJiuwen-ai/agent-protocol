"""Exercise the installer independently of the development checkout layout."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE / "scripts")]
import install
import opa_layout as layout


def test_native_layout_in_nested_checkout(tmp_path):
    root = tmp_path / "extensions/opa"
    scripts = root / "installer/scripts"
    scripts.mkdir(parents=True)
    for name in ("opa_layout.py", "gateway_source.py", "host_versions.json"):
        shutil.copyfile(HERE / "scripts" / name, scripts / name)
    shutil.copyfile(HERE / "build.py", scripts.parent / "build.py")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for rel in ("service/src/opa_service/communication/transport.py",
                "installer/config/opa-ioa-ca.crt", "examples/meeting/alice/workspace/workspace.yaml"):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    subprocess.run(["git", "-C", str(tmp_path), "add", "extensions"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                    "commit", "-qm", "fixture"], check=True)
    subprocess.run([sys.executable, "-I", "-B", "-c", """
import sys, io, zipfile
sys.path.insert(0, sys.argv[1])
import build
assert build.PROJECTS == ["service", "plugins/common", "plugins/worker", "plugins/gateway"]
assert build.CA == "installer/config/opa-ioa-ca.crt"
paths = ["service/src", build.CA, (build.EXAMPLES / "meeting/alice/workspace").as_posix()]
with zipfile.ZipFile(io.BytesIO(build.git("archive", "--format=zip", "HEAD", *paths))) as z:
    assert "service/src/opa_service/communication/transport.py" in z.namelist()
    assert build.CA in z.namelist()
    assert "examples/meeting/alice/workspace/workspace.yaml" in z.namelist()
""", str(scripts.parent)], cwd=tmp_path, check=True)


def test_installer_config_overrides_only_selected_paths(tmp_path):
    config = tmp_path / HERE.name / "config/opa-layout.json"
    config.parent.mkdir(parents=True)
    (tmp_path / "opa-layout.json").write_text("invalid")
    config.write_text(json.dumps({"service": "custom/service"}))
    paths = layout.load_paths(tmp_path)
    assert paths["service"] == tmp_path / "custom/service"
    assert paths["worker"] == tmp_path / layout.DEFAULTS["worker"]


def test_layout_rejects_escape(tmp_path):
    config = tmp_path / HERE.name / "config/opa-layout.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"service": "../outside"}))
    with pytest.raises(ValueError, match="service"):
        layout.load_paths(tmp_path)


def test_source_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "ROOT", tmp_path)
    source = tmp_path / "python/sources"
    for project in layout.PROJECTS:
        for package in (project / "src").iterdir():
            if (package / "__init__.py").is_file():
                (source / package.name).mkdir(parents=True)
    for role in ("gateway", "worker"):
        (tmp_path / f"python/{role}.lock").write_text("[]")
    with pytest.raises(ValueError, match="built-in communication"):
        install.unpack("gateway", tmp_path / "incomplete")
    module = Path("opa_service/communication/transport.py")
    (source / module).parent.mkdir()
    shutil.copyfile(layout.SERVICE / "src" / module, source / module)
    install.unpack("gateway", tmp_path / "gateway")
    install.unpack("worker", tmp_path / "worker")
    assert (tmp_path / "gateway/lib" / module).is_file()
    assert not (tmp_path / "worker/lib/opa_service").exists()
    assert not (tmp_path / "gateway/lib/opa_tool").exists()
