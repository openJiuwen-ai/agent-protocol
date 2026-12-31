"""Run local OPA smoke scenarios and optional deployment checks."""
import argparse
from base64 import urlsafe_b64encode
from contextlib import ExitStack
import json
import ssl
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4


ROOT = Path.cwd()
HERE = Path(__file__).resolve().parent
OPA_ROOT = HERE.parents[3]


def load_tls_fixtures():
    sys.path.insert(0, str(OPA_ROOT / "OPA-service/examples"))
    try:
        from tls_fixtures import TLSFixtures
        return TLSFixtures
    finally:
        sys.path.pop(0)


def available_ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in sockets]


def wait_until(process, description, ready, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"{description} exited with code {code}")
        if ready():
            return
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for {description}")


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def print_debug_trace(workspace):
    for name in ("registry", "agent", "bob-agent"):
        path = workspace / f"{name}.log"
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("OPA_DEBUG "):
                    print(line, flush=True)


def gateway_environment(workspace, registry_port, agent_port, gateway_port, web_port, send):
    import yaml

    config = workspace / "config"
    config.mkdir(parents=True)
    options = {"enabled": True, "organization_center_url": f"http://127.0.0.1:{registry_port}",
               "accounts": {"tui": secrets.token_hex(24)}, "send": send}
    if send.get("peers"):
        options["test_fixtures"] = True
        options["managed_bindings"] = {workspace.name: {"organization": "local-test"}}
    (config / "config-gateway.yaml").write_text(
        yaml.safe_dump({"gateway": {"opa_local_integration": options}}), encoding="utf-8",
    )
    return dict(os.environ, JIUWENSWARM_HOME=str(workspace), AGENT_GATEWAY_HOME=str(workspace),
                AGENT_GATEWAY_CONFIG_DIR=str(config),
                AGENT_GATEWAY_DATA_DIR=str(workspace / "data"), JIUWENSWARM_DATA_DIR=str(workspace / "data"),
                AGENT_SERVER_HOST="127.0.0.1", AGENT_SERVER_PORT=str(agent_port),
                GATEWAY_HOST="127.0.0.1", GATEWAY_PORT=str(gateway_port), WEB_PORT=str(web_port),
                JIUWENSWARM_CONFIG_URL="off", PYTHONIOENCODING="utf-8")


def signing_fixture(workspace):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    keys, public = {}, {}
    for user in ("alice", "bob"):
        key = Ed25519PrivateKey.generate()
        path = workspace / f"{user}.pem"
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        keys[user] = str(path)
        der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        public[user] = urlsafe_b64encode(der).decode().rstrip("=")
    public_file = workspace / "public-keys.json"
    public_file.write_text(json.dumps(public), encoding="utf-8")
    return keys, public_file


def managed_public_keys(workspace, registry, environments):
    public = {}
    code = """
import sys
from agent_gateway.common.paths import get_profile_data_dir
from agent_gateway.opa_service.signing_keys import SigningKeys
store = SigningKeys(get_profile_data_dir() / "opa" / "signing.sqlite3")
print(store.public_key((sys.argv[1], "local-test", sys.argv[2]), create=True))
"""
    for user, env in environments.items():
        result = subprocess.run([sys.executable, "-c", code, f"http://127.0.0.1:{registry}", user],
                                env=env, cwd=ROOT, capture_output=True, text=True, check=True, timeout=30)
        public[user] = result.stdout.strip().splitlines()[-1]
    public_file = workspace / "public-keys.json"
    public_file.write_text(json.dumps(public), encoding="utf-8")
    return public_file


def run_gateway_flow(workspace, *, cross_gateway):
    deadline = time.monotonic() + 170

    def remaining(seconds):
        return max(0, min(seconds, deadline - time.monotonic()))

    registry, alice_agent, alice_gateway, alice_web, bob_agent, bob_gateway, bob_web, peer = available_ports(8)
    workspace.mkdir(parents=True)
    print(f"Logs: {workspace}", flush=True)
    registry_args = [str(OPA_ROOT / "OPA-service/tests/mock_org_center/server.py"), "--port", str(registry),
                     "--seed-bob", "--debug-directory"]
    alice_send = {"identities": {"tui": "alice"}, "local_accounts": ["alice", "bob"]}
    if cross_gateway:
        TLSFixtures = load_tls_fixtures()

        tls = TLSFixtures(workspace / "peer-tls")
        ca = str(tls.directory / "ca.pem")
        alice_node, bob_node = "gateway-alice", "gateway-carol"
        alice_send.update(
            node=alice_node, local_accounts=["alice"],
            peer_ca_file=ca, peer_cert_file=str(tls.directory / f"{alice_node}.pem"),
            peer_key_file=str(tls.directory / f"{alice_node}.key"),
            peers={"bob": {"node": bob_node, "endpoint": f"wss://127.0.0.1:{peer}/opa/peer",
                           "tls_fingerprint": tls.fingerprints[bob_node]}},
        )
        bob_send = {
            "node": bob_node, "local_accounts": ["bob"],
            "peer_ca_file": ca,
            "peers": {"alice": {"node": alice_node, "tls_fingerprint": tls.fingerprints[alice_node]}},
            "peer_listener": {"port": peer, "ca_file": ca,
                              "cert_file": str(tls.directory / f"{bob_node}.pem"),
                              "key_file": str(tls.directory / f"{bob_node}.key")},
        }
        bob_env = gateway_environment(workspace / "bob", registry, bob_agent, bob_gateway, bob_web, bob_send)
    alice_env = gateway_environment(workspace / "alice", registry, alice_agent, alice_gateway, alice_web, alice_send)

    if cross_gateway:
        public_file = managed_public_keys(workspace, registry, {"alice": alice_env, "bob": bob_env})
        registry_args += ["--test-public-keys", str(public_file)]

    with ExitStack() as processes:
        processes.callback(print_debug_trace, workspace)

        def start(name, args, port, env=None, *, timeout=60):
            log = workspace / f"{name}.log"
            with log.open("wb") as output:
                process = subprocess.Popen([sys.executable, *args], cwd=ROOT, env=env,
                                           stdout=output, stderr=subprocess.STDOUT)
            processes.callback(stop, process)
            wait_until(process, name, lambda: listening(port), timeout=remaining(timeout))
            print(f"{name} ready on port {port}", flush=True)
            return process, log

        gateways = []

        def start_gateway(name, port, web, env):
            cmd = ["-c", "from agent_gateway.app_gateway import main; main()", "--port", str(web)]
            gateways.append(start(name, cmd, port, env, timeout=90))

        start("registry", registry_args, registry)
        agent, agent_log = start("agent", [str(HERE / "mock_agent_server.py"), str(alice_agent)], alice_agent)
        if cross_gateway:
            receiver, receiver_log = start("bob-agent", [str(HERE / "mock_agent_server.py"),
                                                          str(bob_agent)], bob_agent)
            start_gateway("bob-gateway", bob_gateway, bob_web, bob_env)
            wait_until(receiver, "Bob peer listener", lambda: listening(peer), timeout=remaining(10))
        else:
            receiver, receiver_log = agent, agent_log
        start_gateway("gateway", alice_gateway, alice_web, alice_env)
        # The pinned host does synchronous channel setup after binding its TUI socket.
        for process, log in gateways:
            wait_until(process, "Gateway channel setup",
                       lambda: "stage=channel_configuration_applied" in log.read_text("utf8", errors="replace"),
                       timeout=remaining(55))
        subprocess.run([sys.executable, str(HERE / "gw_client.py"), f"ws://127.0.0.1:{alice_gateway}/tui"],
                       cwd=ROOT, env=alice_env, check=True, timeout=remaining(45))
        wait_until(agent, "Alice to receive Bob's reply",
                   lambda: "OPA_SEND_OK bob" in agent_log.read_text(encoding="utf-8", errors="replace"), timeout=remaining(20))
        wait_until(receiver, "Bob's secretary to close",
                   lambda: "OPA_SECRETARY_CLOSED opa-" in receiver_log.read_text(encoding="utf-8", errors="replace"),
                   timeout=remaining(20))
    mode = "two Gateways" if cross_gateway else "same Gateway"
    print(f"PASS [{mode}]: OPA_FIND_OK bob; OPA_SEND_OK bob; OPA_SECRETARY_CLOSED", flush=True)


def check_registry_login(url, ca_file):
    import httpx

    origin = urlsplit(url)
    if origin.hostname == "opa-ioa.com":
        raise ValueError("This test requires the legacy REST login protocol")
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment):
        raise ValueError("--registry-url must be an HTTPS origin")
    passwords = {user: os.environ.get(f"OPA_SMOKE_{user.upper()}_PASSWORD") for user in ("alice", "bob")}
    for user, password in passwords.items():
        if not password:
            raise ValueError(f"Set OPA_SMOKE_{user.upper()}_PASSWORD before running the live login check")
    tls = ssl.create_default_context(cafile=ca_file)
    with httpx.Client(base_url=url, verify=tls, trust_env=False, timeout=15) as client:
        for user, password in passwords.items():
            response = client.post("/opa/v1/sessions",
                                   json={"username": user, "password": password, "purpose": "binding"})
            if response.status_code != 200:
                raise RuntimeError(f"Live registry login for {user} returned HTTP {response.status_code}")
            if not response.json().get("accessToken"):
                raise RuntimeError(f"Registry did not return an access token for {user}")
            print(f"PASS [live registry]: {user} login HTTP {response.status_code}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append",
                        choices=("same-gateway", "two-gateways", "secretary", "routing", "peer-async",
                                 "live-registry", "deployed-gateway"),
                        help="Run only the selected scenario. Repeat to select multiple scenarios.")
    parser.add_argument("--live-registry-login", action="store_true",
                        help="Log in to the real registry, replacing the test users' previous binding access tokens")
    parser.add_argument("--registry-url", help="Explicit legacy REST test origin")
    parser.add_argument("--registry-ca", type=Path, help="CA PEM for the live registry")
    parser.add_argument("--deployed-gateway-ws", help="Run the TUI round trip against an existing test deployment")
    args = parser.parse_args()
    scenarios = set(args.scenario or ("same-gateway", "two-gateways", "secretary", "routing", "peer-async"))
    if args.live_registry_login:
        scenarios.add("live-registry")
    if "live-registry" in scenarios and not args.registry_url:
        parser.error("live-registry requires an explicit --registry-url for a legacy REST fixture")
    if args.deployed_gateway_ws:
        scenarios.add("deployed-gateway")
    if "deployed-gateway" in scenarios and not args.deployed_gateway_ws:
        parser.error("deployed-gateway requires --deployed-gateway-ws")
    workspace = ROOT / ".local-home" / "opa-smoke" / uuid4().hex
    if "same-gateway" in scenarios:
        run_gateway_flow(workspace / "local", cross_gateway=False)
    if "two-gateways" in scenarios:
        run_gateway_flow(workspace / "peer", cross_gateway=True)
    if "secretary" in scenarios:
        subprocess.run([sys.executable, str(HERE / "secretary_smoke.py"), str(workspace / "tools")],
                       cwd=ROOT, check=True, timeout=60)
    if "peer-async" in scenarios:
        subprocess.run([sys.executable, str(HERE / "peer_delivery_smoke.py"), str(workspace / "async")],
                       cwd=ROOT, check=True, timeout=60)
    if "routing" in scenarios:
        subprocess.run([sys.executable, "-m", "pytest", str(HERE / "test_web_secretary.py"),
                        str(OPA_ROOT / "OPA-client/gateway/tests/test_native_stream.py"),
                        str(OPA_ROOT / "OPA-client/gateway/tests/test_hook.py"),
                        "-o", "addopts=", "--noconftest", "-p", "no:cacheprovider", "-q"],
                       cwd=ROOT, check=True, timeout=40)
    if "live-registry" in scenarios:
        check_registry_login(args.registry_url, args.registry_ca)
    if "deployed-gateway" in scenarios:
        subprocess.run([sys.executable, str(HERE / "gw_client.py"), args.deployed_gateway_ws],
                       cwd=ROOT, check=True, timeout=45)
        print("PASS [configured deployment]: TUI received Bob's reply", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"FAIL: {exc}") from exc
