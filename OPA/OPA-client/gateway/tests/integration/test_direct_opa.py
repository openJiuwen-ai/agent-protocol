"""Peer SDK over actual WSS. Temporary Registry fixture, no relay."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless

from aiohttp import web
from cryptography.fernet import Fernet
from fixtures import network


async def command(proc, op=None, **params):
    async with asyncio.timeout(30 if op is None else 10):
        if op:
            proc.stdin.write(json.dumps(dict(op=op, **params)).encode() + b"\n")
            await proc.stdin.drain()
        while line := await proc.stdout.readline():
            if line.startswith(b"RESULT "):
                return json.loads(line[7:])
        raise RuntimeError(f"Gateway extension host exited with {await proc.wait()}")


async def wait_for(proc, predicate):
    async with asyncio.timeout(8):
        while not predicate(state := await command(proc, "status")):
            await asyncio.sleep(0.02)
        return state


@skipUnless(os.environ.get("OPA_DIRECT_WS_TEST"), "requires Gateway peer support")
class DirectOpaTests(network.NetworkFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.relay_calls = []
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.url = f"wss://127.0.0.1:{sock.getsockname()[1]}/peer"

    async def relay(self, request):
        self.relay_calls.append(request.path)
        raise web.HTTPForbidden()

    publish = relay

    async def stop_host(self, proc):
        if proc.returncode is None:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            self.assertEqual(proc.returncode, 0)

    def pin(self, cert):
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert((self.root/cert).read_text())).hexdigest()

    async def launch(self, node, agent, target, *, wrong_pin=False, multiple=False):
        listen = node == "gw-b"
        cert = "server" if listen else node
        home = self.root / (node + "-home")
        home.mkdir()
        installer = Path(__file__).resolve().parents[4] / "OPA-installer/scripts/install_gateway_extensions.py"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", str(installer), "--with-peer", "--gateway", os.environ["OPA_GATEWAY_ROOT"],
            "--destination", str(home / "plugins"))
        self.assertEqual(await proc.wait(), 0)
        if listen:
            nodes = {"gw-a": dict(sha256=self.pin("gw-a"))}
            mapping = {network.A: "gw-a"}
            if multiple:
                nodes["gw-c"] = dict(sha256=self.pin("gw-c"))
                mapping[network.C] = "gw-c"
        else:
            nodes = {"gw-b": dict(sha256="0"*64 if wrong_pin else self.pin("server"), url=self.url)}
            mapping = {network.B: "gw-b"}
        driver = dict(role="listen" if listen else "connect", node=node, peers=nodes, backoff=0.05)
        if listen:
            driver.update(url=self.url)
        binding = dict(owner="opa", trust_domain="example.org", protocol=dict(id="opa", wire="legacy-frame-v3"),
                       resolver=dict(id="opa-with-node-map", map=mapping), identity="opa-session",
                       presence="opa-registry", key_resolver="opa-registry",
                       signer="ed25519-local", verifier="ed25519", driver=driver,
                       link_auth=dict(id="mtls", ca_file=self.root/"ca", cert_file=self.root/cert,
                                      key_file=self.root/(cert + ".key")))
        (home/"state.key").write_bytes(Fernet.generate_key())
        (home/"audit.key").write_bytes(os.urandom(32))
        opa = self.deployment()
        del opa["relay"]
        opa.update(enabled=True, peer_binding="collaboration", gateway_id=node, state_directory=home/"state",
                   agents={agent: {"profiles": {"work": dict(enabled=True, version="1", generation=0)}}},
                   gateway_identity=dict(client_cert_file=self.root/node, client_key_file=self.root/(node+".key")),
                   verified_owners={"owner": agent}, state_key_file=home/"state.key", audit_key_file=home/"audit.key")
        cfg = dict(extensions=dict(extension_dirs=home/"plugins/applications", include_package_extensions=False,
                                    enabled=["OPA", "OPA Protocol"], peer_bindings=dict(collaboration=binding)),
                   gateway=dict(opa=opa))
        (home/"config-gateway.yaml").write_text(json.dumps(cfg, default=str), encoding="utf8")
        env = os.environ.copy()
        for name in ("AGENT_GATEWAY_CONFIG_DIR", "AGENT_GATEWAY_HOME", "AGENT_GATEWAY_DATA_DIR",
                     "JIUWENSWARM_HOME", "JIUWENSWARM_DATA_DIR"):
            env[name] = str(home)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", str(Path(__file__).resolve().with_name("direct_process.py")), target,
            env=env, cwd=home, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(self.stop_host, proc)
        state = await command(proc)
        self.assertEqual(state["identity"], agent)
        self.assertEqual(state["route"], self.cards[agent]["route"])
        return proc, state

    async def test_bidirectional_receipt_before_result_and_reconnect(self):
        async with asyncio.timeout(145):
            a, left = await self.launch("gw-a", network.A, network.B)
            b, right = await self.launch("gw-b", network.B, network.A)
            self.assertNotEqual(left["pid"], right["pid"])
            first = await wait_for(a, lambda s: "gw-b" in s["links"])
            self.assertEqual(await command(a, "ping"), right["route"])
            self.assertEqual(await command(b, "ping"), left["route"])
            for sender, receiver in ((a, b), (b, a)):
                await command(sender, "opa_send")
                state = await wait_for(sender, lambda s: s["tasks"] == ["working"] and s["pending"] == 0)
                before = await wait_for(receiver, lambda s: len(s["executions"]) == 1)
                self.assertFalse(state["counts"].get("received_event"))
                await command(receiver, "release")
                result = await command(sender, "result")
                self.assertEqual(result["status"], "replied")
                self.assertIn("answer", str(result))
                after = await command(sender, "status")
                self.assertEqual(after["counts"]["received_event"], 1)
                self.assertEqual(after["pending"], 0)
                self.assertEqual((await command(receiver, "status"))["executions"], before["executions"])
            await command(b, "disconnect", node="gw-a")
            new = await wait_for(a, lambda s: s["links"].get("gw-b", 0) > first["links"]["gw-b"])
            self.assertEqual(new["route"], left["route"])
            self.assertEqual(await command(a, "ping"), right["route"])
            self.assertEqual(self.relay_calls, [])

    async def test_wrong_server_certificate_pin(self):
        async with asyncio.timeout(90):
            b, _ = await self.launch("gw-b", network.B, network.A)
            a, _ = await self.launch("gw-a", network.A, network.B, wrong_pin=True)
            await wait_for(a, lambda s: s["denied"] == ["gw-b"])
            for host in (a, b):
                state = await command(host, "status")
                self.assertEqual(state["links"], {})
                self.assertFalse(state["executions"])

    async def test_three_nodes_isolate_reconnect(self):
        async with asyncio.timeout(145):
            network.certificate(self.root, "gw-c", self.issuer)
            self.agents[network.C] = "gw-c"
            b, listener = await self.launch("gw-b", network.B, network.A, multiple=True)
            a, left = await self.launch("gw-a", network.A, network.B)
            c, third = await self.launch("gw-c", network.C, network.B)
            both = await wait_for(b, lambda s: len(s["links"]) == 2)
            self.assertEqual(await command(b, "ping", agent=network.C), third["route"])
            await command(b, "disconnect", node="gw-a")
            self.assertEqual(await command(c, "ping"), listener["route"])
            new = await wait_for(b, lambda s: s["links"].get("gw-a", 0) > both["links"]["gw-a"])
            self.assertEqual(new["links"]["gw-c"], both["links"]["gw-c"])
            self.assertEqual(new["route"], listener["route"])
            self.assertEqual(await command(b, "ping"), left["route"])
            self.assertEqual(await command(a, "ping"), listener["route"])
            self.assertEqual(self.relay_calls, [])

    async def test_lost_result_sync_recovers_original_task(self):
        async with asyncio.timeout(120):
            b, _ = await self.launch("gw-b", network.B, network.A)
            a, _ = await self.launch("gw-a", network.A, network.B)
            await wait_for(a, lambda s: "gw-b" in s["links"])
            await command(b, "lose_next_event")
            await command(a, "opa_send")
            await wait_for(a, lambda s: s["tasks"] == ["working"] and not s["pending"])
            await command(b, "release")
            await wait_for(b, lambda s: s["counts"].get("sent_event") == 1)
            page = await command(a, "sync")
            self.assertTrue(page["terminal"])
            self.assertEqual((await command(a, "result"))["status"], "replied")
            left = await command(a, "status")
            right = await command(b, "status")
            self.assertEqual(len(right["executions"]), 1)
            self.assertEqual(right["counts"]["received_request"], 2)
            self.assertFalse(left["counts"].get("received_event"))
            self.assertEqual(left["pending"], 0)
            self.assertFalse(self.relay_calls)


    async def test_invalid_signature_and_replay_do_not_reach_opa(self):
        async with asyncio.timeout(120):
            b, _ = await self.launch("gw-b", network.B, network.A)
            a, _ = await self.launch("gw-a", network.A, network.B)
            await wait_for(a, lambda s: "gw-b" in s["links"])
            await command(a, "check_frame_rejection")
            await command(a, "opa_send")
            before = await wait_for(b, lambda s: s["rejected"] == 2 and len(s["executions"]) == 1)
            self.assertEqual(before["counts"]["received_request"], 1)
            await command(b, "release")
            self.assertEqual((await command(a, "result"))["status"], "replied")
            self.assertEqual((await command(b, "status"))["executions"], before["executions"])
            self.assertEqual(self.relay_calls, [])


class NativeReleaseTests(IsolatedAsyncioTestCase):
    async def test_reconcile_only_confirmed_session_absence(self):
        from opa_gateway_plugins.gateway import GatewayBridge
        client = SimpleNamespace(opa_connection=("host", "generation"))
        async def send(request, **kwargs):
            self.assertEqual(request.method, "session.delete")
            self.assertEqual(request.params["session_id"], "secretary")
            return SimpleNamespace(request_id=request.request_id, ok=ok, payload=payload)
        client.send_request = send
        bridge = GatewayBridge.__new__(GatewayBridge)
        bridge.clients = {"a": client}
        bridge.connections = {"a": client.opa_connection}
        bridge.directory = SimpleNamespace(account=lambda agent: agent)
        bridge._target_id = str
        bridge.service = SimpleNamespace(db=SimpleNamespace(get=lambda kind, key:
            dict(session="secretary", target="host") if kind == "native" else ["a", "local"]))
        ok = False
        payload = dict(code="NOT_FOUND", error="session not found")
        await bridge.close("a", "local")
        for ok, payload in [(False, dict(code="NOT_FOUND", error="project not found")),
                            (False, dict(code="FORBIDDEN", error="session not found")),
                            (True, dict(finalizing=True)), (True, dict(stop_pending=True))]:
            with self.assertRaises(RuntimeError):
                await bridge.close("a", "local")
        ok, payload = True, dict(session_id="wrong")
        with self.assertRaises(PermissionError):
            await bridge.close("a", "local")
