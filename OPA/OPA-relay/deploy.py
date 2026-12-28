#!/usr/bin/env python3
"""Install and verify the OPA-relay site on a running Linux Nginx + Nchan."""

import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import ssl
import stat
import subprocess
import tempfile
import time


TEMPLATE = Path(__file__).resolve().parent / "opa-relay.conf"


def render(args):
    if not 1 <= args.port <= 65535:
        raise ValueError("Port must be between 1 and 65535")
    label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    if len(args.server_name) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*", args.server_name):
        raise ValueError("Provide a single DNS hostname or IPv4 address for --server-name")

    settings = {
        "listen": f"{args.port} ssl",
        "server_name": args.server_name,
        "nchan_channel_group": f"opa_relay_{args.server_name.lower()}_{args.port}",
    }
    for directive, path in (("ssl_certificate", args.cert), ("ssl_certificate_key", args.key)):
        if not path.is_absolute() or any(c in str(path) for c in '$"\\\n\r\x00'):
            raise ValueError(f"{directive} requires an absolute literal file path: {path}")
        settings[directive] = f'"{path}"'

    site = TEMPLATE.read_text(encoding="utf-8")
    for directive, value in settings.items():
        site, count = re.subn(rf"(?m)^    {directive} [^;\n]+;$",
                              lambda _: f"    {directive} {value};", site)
        if count != 1:
            raise ValueError(f"Expected one {directive} in {TEMPLATE}")
    generation = hashlib.sha256(site.encode()).hexdigest()
    variable = f"$opa_gen_{generation[:16]}"
    route_header = "        add_header OPA-Route $opa_relay_handshake_route always;"
    if site.count(route_header) != 1:
        raise ValueError(f"Missing unique handshake header in {TEMPLATE}")
    site = site.replace(route_header, route_header + f"\n        add_header X-OPA-Deploy-Generation {variable} always;")
    local_marker = f'map $remote_addr {variable} {{ default ""; 127.0.0.1 {generation}; }}\n'
    return (local_marker + site).encode(), generation


def nginx_command(command, *args):
    # nginx -T includes unrelated sites and may include secrets. Keep stdout local.
    result = subprocess.run([*command, *args], capture_output=True, text=True, errors="replace")
    if result.returncode:
        raise RuntimeError(f"nginx {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def check_config(command, site, server_name, port):
    result = nginx_command(command, "-T")
    included = re.findall(r"(?m)^# configuration file (.+):$", result.stdout)
    if not any(Path(p).resolve() == site for p in included):
        raise RuntimeError(f"Nginx does not include {site}. Check its http include directive.")
    conflict = rf'conflicting server name "{re.escape(server_name)}" on \S+:{port},'
    for warning in result.stderr.splitlines():
        if re.search(conflict, warning, re.IGNORECASE):
            raise RuntimeError(warning)


def reload_and_wait(command, prefix):
    """A successful signal alone does not mean the master accepted the config."""
    config = nginx_command(command, "-T").stdout
    build = shlex.split(nginx_command(command, "-V").stderr.partition("configure arguments:")[2])
    build_paths = dict(token.split("=", 1) for token in build if token.startswith("--") and "=" in token)
    prefix = prefix or Path(build_paths.get("--prefix", "/usr/local/nginx"))
    pid_line = re.search(r"(?m)^\s*pid\s+([^;\n]+);", config)
    pid_path = shlex.split(pid_line[1])[0] if pid_line else build_paths.get("--pid-path", "logs/nginx.pid")
    pid = int((prefix / pid_path).read_text().strip())
    children = Path(f"/proc/{pid}/task/{pid}/children")

    def workers():
        active = set()
        for child in children.read_text().split():
            try:
                title = Path(f"/proc/{child}/cmdline").read_bytes().rstrip(b"\x00 ")
            except (FileNotFoundError, ProcessLookupError):
                continue
            if title == b"nginx: worker process":
                active.add(child)
        return active

    previous = workers()
    if not previous:
        raise RuntimeError(f"No active Nginx workers found under master {pid}")
    nginx_command(command, "-s", "reload")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        current = workers()
        if current and current.isdisjoint(previous):
            return
        time.sleep(0.1)
    raise RuntimeError(f"Nginx master {pid} did not switch to new workers")


@contextmanager
def loopback_http(server_name, port, context, leaf, deadline):
    remaining = min(1.0, deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError("Loopback probe timed out")
    with socket.create_connection(("127.0.0.1", port), timeout=remaining) as tcp:
        with context.wrap_socket(tcp, server_hostname=server_name) as tls:
            if tls.getpeercert(binary_form=True) != leaf:
                raise ssl.SSLError("Nginx is serving a different certificate")
            conn = http.client.HTTPConnection(server_name, port)
            conn.sock = tls
            try:
                yield conn
            finally:
                conn.close()


def probe_relay(server_name, port, context, leaf, generation, deadline):
    path = "/opa/v1/relay"
    with loopback_http(server_name, port, context, leaf, deadline) as invalid:
        invalid.request("GET", path, headers={
            "Upgrade": "websocket", "Connection": "Upgrade",
            "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "invalid",
        })
        with invalid.getresponse() as response:
            if response.status != 400 or response.getheader("OPA-Route") is not None:
                raise RuntimeError("The relay didn't reject an invalid WebSocket handshake")
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii"),
                          usedforsecurity=False).digest()
    with loopback_http(server_name, port, context, leaf, deadline) as subscriber:
        subscriber.request("GET", path, headers={
            "Upgrade": "websocket", "Connection": "Upgrade",
            "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": key,
        })
        with subscriber.getresponse() as ws:
            if ws.status != 101 or ws.getheader("Sec-WebSocket-Accept") != base64.b64encode(accept).decode("ascii"):
                raise RuntimeError(f"Invalid WebSocket handshake (HTTP {ws.status})")
            if ws.getheader("X-OPA-Deploy-Generation") != generation:
                raise RuntimeError("WebSocket served by a different configuration")
            route = ws.getheader("OPA-Route", "")
            if not re.fullmatch(r"r-[0-9a-f]{32}", route):
                raise RuntimeError("Missing or invalid WebSocket route")
            body = f'"{secrets.token_hex(12)}"'.encode("ascii")
            with loopback_http(server_name, port, context, leaf, deadline) as publisher:
                publisher.request("POST", f"{path}/{route}", body, {"Content-Type": "application/json"})
                with publisher.getresponse() as response:
                    if response.status != 201:
                        raise RuntimeError(f"Publication returned HTTP {response.status}")
            # Nchan sends this tiny JSON value as one uncompressed text frame.
            # After a 101, read from the HTTP response's buffered socket stream.
            if ws.fp.read(2) != bytes((0x81, len(body))) or ws.fp.read(len(body)) != body:
                raise RuntimeError("WebSocket did not receive the published probe text")
            subscriber.sock.sendall(b"\x88\x80" + secrets.token_bytes(4))  # Masked Close, no payload.


def check_live(server_name, port, cert, generation, *, timeout=6.0):
    # Trust the provisioned certificate, including a private-CA leaf, for this loopback check.
    context = ssl.create_default_context(cafile=str(cert))
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    pem = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                    cert.read_text(encoding="ascii"), re.DOTALL)
    if pem is None:
        raise ValueError(f"Missing PEM certificate: {cert}")
    configured_leaf = ssl.PEM_cert_to_DER_cert(pem.group())
    deadline = time.monotonic() + max(timeout, 1.0)  # timeout=0 requests a single attempt.
    while True:
        try:
            probe_relay(server_name, port, context, configured_leaf, generation, deadline)
            return
        except (OSError, http.client.HTTPException, RuntimeError) as exc:
            if timeout == 0 or time.monotonic() >= deadline:
                raise RuntimeError(f"Relay verification failed on {server_name}:{port}: {exc}") from exc
        time.sleep(min(0.15, max(0.0, deadline - time.monotonic())))


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace_file(path, data, original=None, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".opa-stage-")
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if original is not None:
                os.fchown(f.fileno(), original.st_uid, original.st_gid)
                mode = stat.S_IMODE(original.st_mode)
            os.fchmod(f.fileno(), mode)
            f.flush()
            os.fsync(f.fileno())
        os.replace(staged, path)
        sync_dir(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def recover(site, journal, command, prefix):
    record = json.loads(journal.read_bytes())
    backup = None
    if record["backup"]:
        if not re.fullmatch(re.escape(f".{site.name}.") + r"[0-9a-f]{32}\.backup", record["backup"]):
            raise RuntimeError(f"Invalid backup name in {journal}")
        backup = site.parent / record["backup"]
    current = site.read_bytes() if site.exists() else None
    original = backup.read_bytes() if backup else None
    if current != original:
        if current is None or hashlib.sha256(current).hexdigest() != record["candidate"]:
            raise RuntimeError(f"{site} was edited independently; examine {journal} before recovery")
        if backup:
            replace_file(site, original, backup.stat())
        else:
            site.unlink()
            sync_dir(site.parent)
    if record["reload"]:
        # Leave the journal and original backup available if even rollback cannot reload.
        reload_and_wait(command, prefix)
    journal.unlink()
    sync_dir(site.parent)
    print(f"Recovered prior state of {site}", flush=True)


def install(args, site, command):
    journal = site.with_name(f".{site.name}.opa-pending")
    if journal.exists():
        recover(site, journal, command, args.prefix)
    content, generation = render(args)
    previous = site.read_bytes() if site.exists() else None
    if content == previous:
        check_config(command, site, args.server_name, args.port)
        try:
            check_live(args.server_name, args.port, args.cert, generation, timeout=0)
        except RuntimeError:
            reload_and_wait(command, args.prefix)
            check_live(args.server_name, args.port, args.cert, generation)
        print(f"Verified {site}")
        return

    backup = None
    if previous is not None:
        backup = site.with_name(f".{site.name}.{secrets.token_hex(16)}.backup")
        os.link(site, backup)
    record = {"backup": backup.name if backup else None,
              "candidate": hashlib.sha256(content).hexdigest(), "reload": False}
    replace_file(journal, json.dumps(record).encode())
    try:
        replace_file(site, content, backup.stat() if backup else None, mode=0o644)
        check_config(command, site, args.server_name, args.port)
        record["reload"] = True
        replace_file(journal, json.dumps(record).encode())
        reload_and_wait(command, args.prefix)
        check_live(args.server_name, args.port, args.cert, generation)
    except (Exception, KeyboardInterrupt) as error:
        try:
            recover(site, journal, command, args.prefix)
        except (ValueError, OSError, RuntimeError) as rollback_error:
            raise RuntimeError(f"{error}. Recovery incomplete ({journal}): {rollback_error}") from error
        raise
    journal.unlink()
    sync_dir(site.parent)
    print(f"Verified {site} on {args.server_name}:{args.port}")
    if backup is not None:
        print(f"Previous site: {backup}")


def deploy(args):
    site = args.site.resolve()
    command = [args.nginx]
    if args.prefix:
        command.extend(["-p", str(args.prefix.resolve()) + "/"])
    if args.nginx_conf:
        command.extend(["-c", str(args.nginx_conf.resolve())])
    # Lock the directory inode. Replacing the site file cannot release this lock.
    directory = os.open(site.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        install(args, site, command)
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, default=Path("/etc/nginx/conf.d/opa-relay.conf"),
                        help="Active site file included by nginx (default: %(default)s)")
    parser.add_argument("--server-name", default="opa-ioa.com")
    parser.add_argument("--port", type=int, default=9001)
    parser.add_argument("--cert", type=Path, default=Path("/etc/opa-center/tls/preview-9000/server.crt"))
    parser.add_argument("--key", type=Path, default=Path("/etc/opa-center/tls/preview-9000/server.key"))
    parser.add_argument("--nginx", default="nginx", help="Nginx executable")
    parser.add_argument("--nginx-conf", type=Path, help="Main nginx.conf for a custom instance")
    parser.add_argument("--prefix", type=Path, help="Nginx prefix for a custom instance")
    args = parser.parse_args()
    try:
        deploy(args)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"Deployment failed: {exc}\n")


if __name__ == "__main__":
    main()
