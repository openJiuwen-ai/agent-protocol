"""Integration with a signed, extracted ZIP, local host checkouts and disposable profiles."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import datetime as dt
import ipaddress
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


pytestmark = pytest.mark.skipif(not os.getenv("OPA_BUNDLE"), reason="requires an extracted release")


@pytest.fixture
def bundle():
    root = Path(os.environ["OPA_BUNDLE"])
    return [sys.executable, "-I", "-B", str(root / "install.py"),
            "--publisher", os.environ["OPA_PUBLISHER"]]


def run(command, cwd, ok=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPA_", "PYTHONPATH", "JIUWENSWARM_"))}
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                            errors="replace", timeout=150)
    assert (result.returncode == 0) == ok, result.stdout + result.stderr
    return result.stdout + result.stderr


def gateway():
    return ["--gateway-root", os.environ["OPA_GATEWAY_ROOT"], "--gateway-python", sys.executable]


def worker():
    return ["--swarm-root", os.environ["OPA_SWARM_ROOT"], "--worker-python", os.environ["OPA_WORKER_PYTHON"]]


def test_relay_all_and_existing_home(tmp_path, bundle):
    home = tmp_path / "a"
    cmd = bundle + gateway() + worker() + ["--web", "--home", str(home)]
    run(cmd, tmp_path)
    assert "NEW instance" in run(cmd, tmp_path, ok=False)
    config = json.loads((home / "gateway/config/config-gateway.yaml").read_bytes())
    assert "relay_url" in config["gateway"]["opa_local_integration"]["send"]
    assert Path(config["extensions"]["install_dir"]) == home / "gateway/packages"
    assert Path(config["extensions"]["install_dir"]).is_dir()
    assert not (home / "gateway/applications/opa_protocol").exists()
    assert (home / "frontend/data/config/config.yaml").is_file()
    assert len(list(home.glob("worker/data/**/local/opa-collaboration-*/manifest.json"))) == 2
    assert len(list(home.glob("worker/data/**/skills/opa-*/SKILL.md"))) == 3
    run([sys.executable, "-I", "-B", str(home / "launch.py"), "check-gateway"], tmp_path)
    lib = home / "gateway/lib"
    assert (lib / "opa_service/core/frame.py").is_file()
    assert not (lib / "opa_gateway_plugins/calendars/opa-calendar").exists()
    assert (lib / "opa_gateway_plugins/workspace/actions.py").is_file()
    assert not (home / "gateway/calendar").exists()
    assert not (lib / "opa_service/peer/codec.py").exists()
    for module in ("peer/codec", "native_gateway/web_secretary", "calendars/agenda_reader"):
        assert (lib / f"opa_gateway_plugins/{module}.py").is_file()
    # Prove the plugin has no fallback calendar without .pth, PYTHONPATH or a source checkout.
    run([sys.executable, "-I", "-S", "-B", "-c", """
import sys, os, asyncio, json
from pathlib import Path
from types import SimpleNamespace
root = Path(sys.argv[1]) / "gateway"
sys.path.extend([str(root.parent), str(root / "lib"), str(root / "vendor"),
                 str(Path(sys.executable).parents[1] / "Lib/site-packages")])
import launch
from opa_gateway_plugins.calendars import CalendarIdentity, calendar_for
from opa_gateway_plugins.calendars import NotConfigured
os.environ.pop("OPA_WORKSPACE_HOME", None)
os.environ.pop("OPA_CALENDAR_BINDINGS", None)
os.environ.pop("OPA_CALENDAR_PROVIDER", None)
os.environ.pop("OPA_CALENDAR_MOCK_ROOT", None)
launch.environment("gateway", json.loads((root.parent / "instance.json").read_bytes()),
                   SimpleNamespace(action="gateway", agent_port=1, tui_port=2, backend_port=3, web_port=4))
assert "OPA_CALENDAR_PROVIDER" not in os.environ
assert "OPA_CALENDAR_MOCK_ROOT" not in os.environ
os.environ["OPA_CALENDAR_PROVIDER"] = "mock"
try:
    calendar_for(CalendarIdentity("lab.test", "alice", "desk", "1"))
except NotConfigured:
    pass
else:
    raise RuntimeError("Unexpected calendar")
""", str(home)], tmp_path)


def test_direct_gateway(tmp_path, bundle):
    home = tmp_path / "b"
    pins = certificates(tmp_path)
    spec = json.loads((Path(os.environ["OPA_BUNDLE"]) / "config/direct.example.json").read_bytes())
    spec["resolver"]["map"] = {"bob/desk@opa-ioa.com": "gateway-bob"}
    spec["driver"]["peers"]["gateway-bob"].update(sha256=pins[1], url="wss://127.0.0.1:19080/peer")
    spec["link_auth"].update(ca_file=str(tmp_path / "ca.pem"), cert_file=str(tmp_path / "node0.pem"),
                             key_file=str(tmp_path / "node0.key"))
    binding = tmp_path / "direct.json"
    binding.write_text(json.dumps(spec))
    cmd = bundle + gateway() + ["--target", "gateway", "--home", str(home),
          "--profile", "direct", "--binding", str(binding), "--account", "alice", "--agent", "desk"]
    run(cmd, tmp_path)
    assert (home / "gateway/applications/opa_protocol/extension.py").is_file()
    assert (home / "gateway/lib/opa_tool_common").is_dir()
    assert not (home / "gateway/lib/opa_tool").exists()
    assert not (home / "worker").exists()
    assert "relay_url" not in (home / "gateway/config/config-gateway.yaml").read_text()


def test_worker_only(tmp_path, bundle):
    home = tmp_path / "worker"
    run(bundle + worker() + ["--target", "worker", "--home", str(home)], tmp_path)
    assert not (home / "gateway").exists()
    assert not (home / "worker/lib/opa_service").exists()
    assert (home / "worker/lib/opa_tool").is_dir()
    assert (home / "worker/lib/opa_tool_common").is_dir()
    assert not (home / "worker/lib/opa_gateway_plugins").exists()
    native = Path(os.environ["OPA_SWARM_ROOT"]) / "jiuwenswarm/resources/config.yaml"
    private = home / "worker/data/config/config.yaml"
    assert private.read_bytes() == native.read_bytes()
    assert not private.samefile(native)


def test_host_mismatch_and_failed_stage_leave_no_instance(tmp_path, bundle):
    home = tmp_path / "missing"
    wrong_host = ["--gateway-root", os.environ["OPA_SWARM_ROOT"], "--gateway-python", sys.executable]
    flags = ["--target", "gateway", "--home", str(home), "--account", "alice", "--agent", "desk"]
    assert "Expected " in run(bundle + wrong_host + flags, tmp_path, ok=False)
    assert not home.exists()
    bad_python = gateway()
    bad_python[-1] = str(tmp_path / "missing.exe")
    run(bundle + bad_python + flags, tmp_path, ok=False)
    assert not home.exists()
    assert not list(tmp_path.glob("opa-install-*"))


def certificates(root):
    now = dt.datetime.now(dt.timezone.utc)

    def issue(name, issuer=None):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (x509.CertificateBuilder().subject_name(subject)
                   .issuer_name(issuer[0].subject if issuer else subject)
                   .serial_number(x509.random_serial_number()).public_key(key.public_key())
                   .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(hours=8))
                   .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True))
        if issuer:
            san = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
            usage = x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH])
            builder = builder.add_extension(san, False).add_extension(usage, False)
            with os.fdopen(os.open(root / f"{name}.key", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
        cert = builder.sign(issuer[1] if issuer else key, hashes.SHA256())
        (root / f"{name}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        return cert, key

    ca = issue("ca")
    return [issue(f"node{i}", ca)[0].fingerprint(hashes.SHA256()).hex() for i in range(2)]
