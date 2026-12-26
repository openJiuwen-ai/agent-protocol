"""Run on a Linux test host or in a private network namespace with loopback up.

Requires nginx, a matching dynamic Nchan module, openssl and websockets==16.0.
Each case launches its own Nginx master using temporary files and ephemeral ports.
"""

import asyncio
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest


COMPONENT = Path(__file__).resolve().parents[1]
SMOKE = COMPONENT / "tests/check_relay.py"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class DeployTest(unittest.TestCase):
    def generate_certificate(self):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", self.key, "-out", self.cert], check=True, capture_output=True)

    def setUp(self):
        binary = os.environ.get("NGINX_BIN", "nginx")
        module = Path(os.environ.get("NCHAN_MODULE", "/usr/lib/nginx/modules/ngx_nchan_module.so"))
        if not shutil.which(binary) or not module.is_file():
            self.skipTest("Requires Linux Nginx with Nchan (NGINX_BIN, NCHAN_MODULE)")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.root.chmod(0o711)
        self.site = self.root / "sites" / "relay.conf"
        self.site.parent.mkdir()
        self.cert, self.key = self.root / "cert.pem", self.root / "key.pem"
        self.generate_certificate()
        self.control_port = free_port()
        config = self.root / "nginx.conf"
        user = ""
        if os.getuid() == 0:
            group = subprocess.check_output(["id", "-gn", "nobody"], text=True).strip()
            user = f"user nobody {group};"
        config.write_text(f"""
load_module "{module}";
{user}
worker_processes 1;
pid nginx.pid;
error_log error.log notice;
events {{ worker_connections 128; }}
http {{
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path f;
    scgi_temp_path s;
    uwsgi_temp_path u;
    server {{ listen 127.0.0.1:{self.control_port}; return 204; }}
    include sites/*.conf;
}}
""")
        master = subprocess.Popen([binary, "-p", str(self.root) + "/", "-c", config,
                                   "-e", "stderr", "-g", "daemon off;"])

        def stop_master():
            master.terminate()
            master.wait(timeout=10)

        self.addCleanup(stop_master)
        for _ in range(100):
            if master.poll() is not None:
                self.fail((self.root / "error.log").read_text())
            if (self.root / "nginx.pid").is_file():
                break
            time.sleep(.03)
        self.assertTrue((self.root / "nginx.pid").is_file())
        self.port = free_port()
        self.cli = [sys.executable, COMPONENT / "deploy.py", "--nginx", binary,
                    "--nginx-conf", config, "--prefix", self.root, "--site", self.site,
                    "--server-name", "127.0.0.1", "--port", str(self.port),
                    "--cert", self.cert, "--key", self.key]

    def deploy(self, *args, success=True):
        result = subprocess.run([*self.cli, *args], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)

    def test_first_install_repeat_and_certificate_renewal(self):
        self.deploy()
        subprocess.run([sys.executable, SMOKE, f"wss://127.0.0.1:{self.port}/opa/v1/relay",
                        "--ca", self.cert], check=True, timeout=30)
        old = self.site.stat()
        log = self.root / "error.log"
        reloads = log.read_text().count("reconfiguring")
        self.assertGreater(reloads, 0)
        self.deploy()
        self.assertEqual(self.site.stat().st_ino, old.st_ino)
        self.assertEqual(log.read_text().count("reconfiguring"), reloads)
        self.generate_certificate()
        self.deploy()
        self.assertEqual(self.site.stat().st_ino, old.st_ino)
        self.assertGreater(log.read_text().count("reconfiguring"), reloads)

    def test_failed_first_install_leaves_no_site(self):
        self.deploy("--port", "65536", success=False)
        self.assertFalse(self.site.exists())
        self.deploy("--key", self.root / "missing.key", success=False)
        self.assertFalse(self.site.exists())
        unused = self.root / "unused.conf"
        self.deploy("--site", unused, success=False)
        self.assertFalse(unused.exists())

    @unittest.skipIf(sys.version_info < (3, 11), "CLI receiver requires Python 3.11")
    def test_command_line_round_trip_and_exit(self):
        self.deploy()
        cli = [sys.executable, COMPONENT / "client/relay_client.py",
               "--url", f"wss://127.0.0.1:{self.port}/opa/v1/relay", "--ca", self.cert]
        state = self.root / "receiver"
        route_file = state / "route.json"
        with subprocess.Popen([*cli, "receive", "--state", state, "--auto-reply", "收到"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as receiver:
            try:
                deadline = time.monotonic() + 5
                while not route_file.exists() and time.monotonic() < deadline and receiver.poll() is None:
                    time.sleep(.05)
                self.assertTrue(route_file.exists(), "receiver did not announce its route")
                route = json.loads(route_file.read_bytes())["route"]
                result = subprocess.run([*cli, "send", "--tenant", route, "--message", "你好"],
                                        capture_output=True, encoding="utf-8", timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([json.loads(line) for line in result.stdout.splitlines()],
                                 [{"status": 201, "tenant": route}, {"reply": "收到"}])
            finally:
                receiver.send_signal(signal.SIGINT)
                try:
                    messages, logs = receiver.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    receiver.kill()
                    raise
        self.assertEqual(receiver.returncode, 0, logs)
        self.assertEqual(json.loads(json.loads(messages)["raw"])["message"], "你好")
        self.assertFalse(route_file.exists())

    def test_parallel_sites_have_separate_channels(self):
        from websockets.asyncio.client import connect

        self.deploy()
        other_port = free_port()
        self.deploy("--site", self.site.with_name("parallel.conf"), "--port", str(other_port))
        context = ssl.create_default_context(cafile=str(self.cert))

        def post(port, route):
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=3)
            try:
                conn.request("POST", f"/opa/v1/relay/{route}", b"123",
                             {"Content-Type": "application/json"})
                return conn.getresponse().status
            finally:
                conn.close()

        async def receive():
            uri = f"wss://127.0.0.1:{self.port}/opa/v1/relay"
            async with connect(uri, ssl=context, proxy=None, open_timeout=3) as peer:
                route = peer.response.headers["OPA-Route"]
                self.assertEqual(post(other_port, route), 202)
                self.assertEqual(post(self.port, route), 201)
                self.assertEqual(await asyncio.wait_for(peer.recv(), 3), "123")

        asyncio.run(receive())

    def test_failed_upgrade_restores_previous_site(self):
        previous_port = free_port()
        previous = f"server {{ listen 127.0.0.1:{previous_port}; return 203; }}\n".encode()
        self.site.write_bytes(previous)

        def wait_status(port, expected):
            deadline = time.monotonic() + 5
            while True:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                try:
                    conn.request("GET", "/")
                    self.assertEqual(conn.getresponse().status, expected)
                    return
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.05)
                finally:
                    conn.close()

        # Activate the previous site's HTTP endpoint before attempting the upgrade.
        master_pid = int((self.root / "nginx.pid").read_text())
        os.kill(master_pid, signal.SIGHUP)
        wait_status(previous_port, 203)
        # A valid configuration with a mismatched TLS name fails after the reload.
        self.deploy("--server-name", "wrong.example", success=False)
        self.assertEqual(self.site.read_bytes(), previous)
        wait_status(previous_port, 203)
        wait_status(self.control_port, 204)


if __name__ == "__main__":
    unittest.main()
