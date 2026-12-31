"""Exercise a real build in temporary storage. Requires OPA_WHEELHOUSE."""
import os
from pathlib import Path
from zipfile import ZipFile
from hashlib import sha256
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from build import build, layout
from verify import verify


@pytest.mark.skipif(not os.getenv("OPA_WHEELHOUSE"), reason="requires offline wheels")
def test_workspace_archive_is_fresh_and_role_scoped(tmp_path):
    archives = []
    for index in range(2):
        target = tmp_path / f"local-{index}.zip"
        hashes = build(target, Path(os.environ["OPA_WHEELHOUSE"]), Ed25519PrivateKey.generate(), None,
                       oap_branch=False)
        assert hashes["ArchiveSha256"] == sha256(target.read_bytes()).hexdigest()
        archives.append(hashes)
        with ZipFile(target) as z:
            assert sha256(z.read("public.key")).hexdigest() == hashes["Publisher"]
            assert json.loads(z.read("plugin.yaml"))["source"] == "local-test-sources"
            assert json.loads(z.read("plugin.yaml"))["gateway_branch"] == "feature/OAP"
            assert not any(n.endswith(".patch") for n in z.namelist())
            assert not any(n.startswith("python/wheels/") for n in z.namelist())
            source = "opa_gateway_plugins/workspace/runner.py"
            assert z.read("python/sources/" + source) == (
                layout.GATEWAY / "src" / source).read_bytes()
            assert b"quickjs_ng-" in z.read("python/gateway.lock")
            assert b"quickjs_ng-" not in z.read("python/worker.lock")
    assert archives[0]["Publisher"] != archives[1]["Publisher"]
    assert archives[0]["ArchiveSha256"] != archives[1]["ArchiveSha256"]


@pytest.mark.skipif(not os.getenv("OPA_WHEELHOUSE"), reason="requires offline wheels")
def test_signed_bundle(tmp_path):
    target = tmp_path / "release.zip"
    key = Ed25519PrivateKey.generate()
    build(target, Path(os.environ["OPA_WHEELHOUSE"]), key)
    root = tmp_path / "release"
    with ZipFile(target) as z:
        assert z.testzip() is None
        assert len(z.namelist()) == len(set(z.namelist()))
        z.extractall(root)
    fingerprint = sha256((root / "public.key").read_bytes()).hexdigest()
    assert verify(root, fingerprint)["profiles"] == ["relay", "direct"]
    with pytest.raises(ValueError, match="publisher"):
        verify(root, "0" * 64)
    for entry in ("install.py", "install.ps1", "launch.py", "lifecycle.py", "existing.py", "bootstrap.py", "README.md"):
        assert (root / entry).is_file()
    assert len(list((root / "python/wheels").glob("*.whl"))) == 4
    examples = root / "config/examples"
    assert len(list(examples.glob("*/*/workspace/workspace.yaml"))) == 5
    assert (examples / "meeting/alice/workspace/tools/calendar/main.js").is_file()
    assert not list(examples.rglob("policy.yaml"))
    wheels = root / "python/wheels"
    with ZipFile(next(wheels.glob("openjiuwen_opa_tool-*.whl"))) as tool:
        names = set(tool.namelist())
        assert "opa_tool/jiuwenswarm/collaboration/manifest.json" in names
        assert "opa_tool/jiuwenswarm/agent_extensions/opa_bindings/extension.yaml" in names
        assert "opa_tool/jiuwenswarm/frontend/index.tsx" not in names
        assert sum(n.endswith("/SKILL.md") for n in names) == 3
        assert not any(n.startswith(("opa_gateway_plugins/", "opa_tool/calendars/")) for n in names)
        assert not names.intersection({"opa_tool/hook.py", "opa_tool/e2a.py", "opa_tool/collaboration/runtime.py"})
    with ZipFile(next(wheels.glob("openjiuwen_opa_service-*.whl"))) as service:
        names = service.namelist()
        assert "opa_service/communication/transport.py" in names
        assert "opa_service/core/frame.py" in names
        assert not any(n.startswith(("opa_service/peer/", "opa_service/web_")) for n in names)
        assert not set(names).intersection({"opa_service/core/compat.py", "opa_service/secretary_view.py"})
    with ZipFile(next(wheels.glob("openjiuwen_opa_gateway_plugins-*.whl"))) as gateway:
        assert not any("/opa-calendar/" in name for name in gateway.namelist())
        for path in ("workspace/runner.py", "workspace/actions.py",
                     "peer/codec.py", "peer/transport.py", "peer/providers.py",
                     "native_gateway/compat.py", "native_gateway/web_workbench.py",
                     "native_gateway/secretary_view.py", "native_gateway/web_secretary.py",
                     "calendars/agenda_reader.py", "native_gateway/runtime.py", "collaboration/contracts.py",
                     "collaboration/dispatch.py", "e2a.py", "hook.py", "owner_panel.js"):
            assert "opa_gateway_plugins/" + path in gateway.namelist()
        for path in ("runtime.py", "api.py", "extended/contracts.py"):
            assert "opa_gateway_plugins/collaboration/" + path not in gateway.namelist()
    for role, count in [("worker", 2), ("gateway", 3)]:
        names = json.loads((root / f"python/{role}.lock").read_bytes())
        assert sum(n.startswith("python/wheels/") for n in names) == count
        assert any("/openjiuwen_opa_tool_common-" in n for n in names)
        assert any("/openjiuwen_opa_tool-" in n for n in names) == (role == "worker")
        assert any("/quickjs_ng-" in n for n in names) == (role == "gateway")
        assert all((root / n).is_file() for n in names)
    assert len(list(root.glob("worker/skills/*/SKILL.md"))) == 3
    assert len(list(root.glob("worker/plugins/*/manifest.json"))) == 2
    assert not list(root.rglob("*.sqlite*"))
    assert not (root / "calendar").exists()
    (root / "config/trust/opa-ioa-ca.crt").write_bytes(b"edited")
    with pytest.raises(ValueError, match="Changed file"):
        verify(root, fingerprint)
