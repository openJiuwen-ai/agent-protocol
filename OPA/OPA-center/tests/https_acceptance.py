"""End-to-end V3 tests against a disposable, CA-verified HTTPS instance."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import time
import uuid

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
PATH = "/opa/v1/center"
SPEC = yaml.safe_load((ROOT / "openapi.yaml").read_text(encoding="utf-8"))
METHODS = SPEC["paths"][PATH]["post"]["x-opa-rpc-methods"]
ERRORS = set()
CALLS = set()
COUNT = 0


def check(schema, value):
    validator = Draft202012Validator({"components": SPEC["components"], **schema})
    error = next(validator.iter_errors(value), None)
    if error:
        # Avoid including credentials in assertion failures and CI logs.
        raise AssertionError((error.json_path, error.validator, schema))


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class Service:
    def __init__(self, binary, tmp, model):
        self.root = tmp
        self.db = tmp / "registry.db"
        self.password = secrets.token_urlsafe()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"https://localhost:{self.port}{PATH}"
        self.run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                 "-keyout", "key", "-out", "ca")
        self.tls = ssl.create_default_context(cafile=str(tmp / "ca"))
        (tmp / "cursor").write_bytes(secrets.token_bytes(32))
        (tmp / "password").write_text(self.password)
        self.config = {
            "listen": f"127.0.0.1:{self.port}", "publicUrl": self.url, "database": self.db.name,
            "bootstrap": {"username": "ADMIN", "passwordFile": "password"},
            "discovery": {"modelDir": str(model), "cursorKeyFile": "cursor"},
            "tls": {"certFile": "ca", "keyFile": "key"},
        }
        self.cmd = [str(binary.resolve()), "--config", str(tmp / "test.yaml")]
        self.process = None

    def run(self, *cmd):
        return subprocess.run(cmd, cwd=self.root, check=True, capture_output=True).stdout

    def configure(self):
        (self.root / "test.yaml").write_text(yaml.safe_dump(self.config))

    def start(self):
        self.configure()
        self.process = subprocess.Popen(self.cmd)
        for _ in range(150):
            if self.process.poll() is not None:
                raise RuntimeError("server exited")
            try:
                assert b'html' in self.http(None, path=PATH + "/")[0]
                return
            except (ConnectionError, OSError):
                time.sleep(.1)
        raise TimeoutError("registry")

    def stop(self):
        if self.process:
            self.process.terminate()
            self.process.wait(timeout=5)
            self.process = None

    def http(self, data, headers=None, status=200, path=PATH):
        conn = http.client.HTTPSConnection("localhost", self.port, context=self.tls, timeout=12)
        try:
            conn.request("GET" if data is None else "POST", path, body=data,
                         headers={"Content-Type": "application/json", **(headers or {})})
            res = conn.getresponse()
            raw = res.read()
            assert res.status == status, (res.status, status)
            if status == 200:
                assert res.getheader("Cache-Control") == "no-store"
            return raw, res.headers
        finally:
            conn.close()

    def call(self, method, params, auth=None, error=None, rid=None):
        global COUNT
        rid = str(uuid.uuid4()) if rid is None else rid
        request = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        raw, headers = self.http(json.dumps(request).encode(), auth)
        packet = json.loads(raw)
        assert packet["id"] == rid and packet["jsonrpc"] == "2.0"
        check({"$ref": "#/components/schemas/CenterRpcResponse"}, packet)
        received = packet.get("error", {}).get("data", {}).get("errorCode")
        assert received == error, (method, params.get("resource"), received, error)
        COUNT += 1
        CALLS.add(method)
        if error:
            ERRORS.add(error)
            if method != "CreateSession" and error == "UNAUTHENTICATED" and auth and "Cookie" in auth and len(auth) == 1:
                assert "Max-Age=0" in headers["Set-Cookie"]
            return
        check(METHODS[method]["params"], params)
        result = packet["result"]
        spec = METHODS[method]
        if method == "Create" and not auth:
            check(spec["anonymousParams"], params)
        check(spec["resultByResource"][params["resource"]] if "resultByResource" in spec else spec["result"], result)
        if method == "CreateSession" and result["purpose"] == "management":
            cookie = headers["Set-Cookie"]
            assert all(s in cookie for s in ["Secure", "HttpOnly", "SameSite=Strict", "Path=" + PATH])
            return {"Cookie": cookie.split(";")[0]}
        if method == "CloseSession" and result.get("closed"):
            assert "Max-Age=0" in headers["Set-Cookie"]
        return result

    def manage(self, user="admin"):
        return self.call("CreateSession", {"purpose": "management", "username": user, "password": self.password})

    def login(self, user, **params):
        result = self.call("CreateSession", {"username": user, "password": self.password, **params})
        return {"Authorization": "Bearer " + result["accessToken"]}

    def key(self):
        path = str(uuid.uuid4())
        self.run("openssl", "genpkey", "-algorithm", "Ed25519", "-out", path)
        return path, b64(self.run("openssl", "pkey", "-in", path, "-outform", "DER", "-pubout"))

    def signed(self, auth, seq, kid, key, method="ReportHeartbeat", **extra):
        body = {"seq": seq, **extra}
        sig = {"kid": kid, "alg": "EdDSA"}
        token = auth["Authorization"].split(" ")[1]
        envelope = {"aud": self.url, "tokenHash": "sha256:" + hashlib.sha256(token.encode()).hexdigest(),
                    "params": body, "sig": sig, "method": method}
        canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        (self.root / "input").write_bytes(b"OPA3-CONTROL\n" + canonical)
        raw = self.run("openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", "input")
        return {**body, "sig": {**sig, "value": b64(raw)}}


def suite(s, clock):
    call = s.call
    s.config["permission"] = {"preset": "regulated"}
    s.start()
    (s.root / "password").unlink()
    for data, headers, status in [
        (b'{"jsonrpc":"2.0","method":"Query","id":1,"params":{"a":1,"a":2}}', {}, 400),
        (b'{}', {"Origin": "https://other.test"}, 403),
        (b'{}', {"Host": "other.test"}, 400),
        (b'{}', {"Content-Type": "text/plain"}, 415),
        (b'{' + b' ' * 1048576, {}, 413),
        (b'[]', {}, 400),
    ]:
        s.http(data, headers, status)
    s.http(None, path="/ard/v1/agents", status=404)
    call("Query", {"resource": "profile"}, error="UNAUTHENTICATED")
    call("CreateSession", {"username": "admin", "password": "wrong"}, error="UNAUTHENTICATED")
    admin = s.manage()

    def one(resource, name, auth=admin):
        key = "username" if resource == "user" else "name"
        return call("Query", {"resource": resource, "filter": {key: name}}, auth)["items"][0]

    def edit(resource, name, patch, auth=admin, error=None):
        item = one(resource, name, auth)
        key = "username" if resource == "user" else "name"
        return call("Update", {"resource": resource, "filter": {key: name},
                               "revision": item["revision"], "patch": patch}, auth, error)

    assert one("user", "ADMIN")["defaultAgent"] is None
    assert one("user", "ADMIN")["permissions"] == []
    call("Create", {"resource":"user", "data":{}}, error="FORBIDDEN")
    edit("user", "admin", {"role": "user"}, error="INVALID_STATE")
    call("CreateSession", {"username": "admin", "password": s.password}, error="NO_DEFAULT")
    first = {"resource": "user", "data": {"username": "Alice", "password": s.password,
             "displayName": "孙岚", "agent": {"name": "work", "profile": {
                 "name": "信贷秘书", "description": "负责北京海淀区信贷业务"}}}}
    with ThreadPoolExecutor(4) as pool:
        writes = list(pool.map(lambda i: call("Create", first, admin, rid=1), range(4)))
    assert all(v == writes[0] for v in writes)
    old = writes[0]
    call("Create", first, admin, "ALREADY_EXISTS", rid="1")
    call("Create", {**first, "data": {**first["data"], "password": "changed"}}, admin,
         "IDEMPOTENCY_CONFLICT", rid=1)
    call("Create", {"resource": "agent", "data": {"name": "lab", "username": "alice",
         "userRevision": old["userRevision"]}}, admin, "FORBIDDEN")
    assert one("user", "alice")["revision"] == old["revision"]
    edit("agent", "work", {"description": "工作助手"})
    call("Delete", {"resource": "user", "filter": {"username": "alice"}, "revision": old["revision"]},
         admin, "REVISION_CONFLICT")
    call("Delete", {"resource": "agent", "filter": {"name": "work"},
         "revision": one("agent", "work")["revision"]}, admin, "HAS_CHILDREN")
    call("Create", {"resource": "user", "data": {"username": "bob", "password": s.password,
         "agent": {"name": "other", "profile": {"name": "联系人"}}}}, admin)
    bob = s.manage("bob")
    me = s.manage("alice")
    create_card = {"resource": "profile", "data": {"agent": "work", "name": "实验室"}}
    call("Create", create_card, me, "FORBIDDEN")
    edit("user", "alice", {"permissions": ["profile.create", "profile.update"]})
    card = call("Create", create_card, me)
    assert not one("profile", "实验室")["enabled"]
    assert not one("profile", "实验室")["visible"]
    before = one("profile", "实验室")
    edit("profile", card["name"], {"description":"不能只写一半", "enabled": True}, me, "FORBIDDEN")
    assert one("profile", "实验室") == before
    edit("user", "alice", {"permissions": ["profile.create", "profile.update", "profile.setEnabled", "profile.setVisibility"]})
    edit("profile", card["name"], {"enabled": True, "visible": False, "skills": [
        {"name": "信贷分析", "id": "risk", "tags": ["信贷"], "description": "授信评估"}],
        "semanticOptIn": True, "availability": "away", "unreachableHint": "请稍后再试"}, me)
    assert call("Query", {"resource": "profile", "text": "", "filter": {"skills": "RISK"}}, me)["items"]
    assert [v["name"] for v in call("Query", {"resource": "profile"}, bob)["items"]] == ["联系人"]
    edit("user", "alice", {"permissions": []})
    edit("profile", "实验室", {"visible": True}, me, "FORBIDDEN")
    call("Create", {"resource": "profile", "data": {"agent": "work", "name": "x"}}, bob, "FORBIDDEN")
    call("Query", {"resource": "profile", "filter": {}}, me, "INVALID_PARAMS")
    call("Query", {"resource": "profile", "limit": 101}, me, "INVALID_PARAMS")
    call("Query", {"resource": "agent", "text": "信贷"}, me, "INVALID_PARAMS")
    first_page = call("Query", {"resource": "profile", "limit": 1}, admin)
    cursor = first_page["nextCursor"]
    call("Query", {"resource": "profile", "limit": 1, "cursor": cursor}, me, "INVALID_CURSOR")
    assert call("Query", {"resource": "profile", "limit": 1, "cursor": cursor}, admin)["items"]
    edit("profile", "信贷秘书", {"displayName": "海淀"})
    call("Query", {"resource": "profile", "limit": 1, "cursor": cursor}, admin, "INVALID_CURSOR")

    hb = "ReportHeartbeat"
    close = "CloseSession"
    for agents, code in ((["work", "lab"], "FORBIDDEN"), (["work", "work"], "INVALID_PARAMS")):
        call("CreateSession", {"username": "alice", "password": s.password, "agents": agents}, error=code)
    pending = s.login("alice", agents=["work"])
    call("Query", {"resource": "agent"}, pending, "INVALID_STATE")
    for _ in range(2):
        assert call(close, {}, pending) == {"agents": []}
    group = s.login("alice", agents=["work"])
    call("Query", {"resource": "user"}, {**group, **admin}, "UNAUTHENTICATED")
    route = lambda: "r-" + secrets.token_hex(16)
    key, pub = s.key()
    other_key, pub2 = s.key()
    initial = {"seq": 1, "route": route(), "publicKeys": [pub, pub2]}
    call(hb, {**initial, "publicKeys": [pub, pub]}, group, "INVALID_PARAMS")
    result = call(hb, initial, group)
    assert result == call(hb, initial, group)
    assert result["agents"] == ["work"]
    kid, second = result["kids"]
    call(hb, {**initial, "route": route()}, group, "IDEMPOTENCY_CONFLICT")
    call(close, {}, group, "INVALID_STATE")
    assert one("agent", "work")["keys"][1]["publicKey"] == pub2
    assert one("profile", "信贷秘书", bob)["route"] == initial["route"]
    assert one("agent", "work", bob)["route"] == initial["route"]
    assert not call("Query", {"resource": "profile", "text": "", "filter": {"name": "实验室"}}, bob)["items"]
    hit = call("Query", {"resource": "profile", "text": "负责北京海淀区信贷业务",
                         "filter": {"keyword": "孙岚"}}, bob)["items"][0]
    assert hit["name"] == "信贷秘书" and "revision" not in hit and "visible" not in hit
    assert one("profile", "实验室", group)["visible"] is False
    call("Create", create_card, group, "FORBIDDEN")
    signed = s.signed(group, 2, kid, key)
    call(hb, {**signed, "route": route()}, group, "UNAUTHENTICATED")
    call(hb, s.signed(group, 4, kid, key), group, "INVALID_SEQUENCE")
    answer = call(hb, signed, group)
    assert answer["bindingVersion"] == result["bindingVersion"]
    s.stop()
    s.start()
    assert call(hb, signed, group) == answer

    new = s.login("alice")
    key3, pub3 = s.key()
    online = {"seq": 1, "route": route(), "publicKeys": [pub3]}
    call(hb, {**online, "publicKeys": [pub]}, new, "INVALID_PARAMS")
    assert one("agent", "work")["route"] == initial["route"]
    replacement = call(hb, online, new)
    third = replacement["kids"][0]
    call(hb, signed, group, "BINDING_REPLACED")
    call(hb, s.signed(group, 3, second, other_key), group, "BINDING_REPLACED")
    assert one("agent", "work")["route"] == online["route"]

    def history(agent, kid, auth=admin):
        return call("Query", {"resource": "publicKey", "filter": {"agent": agent, "kid": kid}}, auth)["items"]

    assert history("work", kid)[0]["status"] == "retired"
    assert history("work", second)[0]["status"] == "retired"
    assert history("work", kid, bob) == []
    assert history("work", kid, new)[0]["status"] == "retired"
    revoke = {"resource": "publicKey", "filter": {"username": "alice", "kid": kid},
              "patch": {"status": "revoked"}}
    call("Update", revoke, me, "FORBIDDEN")
    for _ in range(2):
        assert call("Update", revoke, admin)["status"] == "revoked"
    assert history("work", second)[0]["status"] == "retired"
    call("Query", {"resource": "agent"}, group, "BINDING_REPLACED")
    key4, pub4 = s.key()
    rotation = s.signed(new, 2, third, key3, publicKeys=[pub4])
    switched = call(hb, rotation, new)
    assert call(hb, rotation, new) == switched
    assert switched["bindingVersion"] > replacement["bindingVersion"]
    fourth = switched["kids"][0]
    call(hb, s.signed(new, 3, third, key3), new, "UNAUTHENTICATED")
    assert history("work", third)[0]["status"] == "retired"
    if clock:
        expiry = datetime.fromisoformat(switched["expiresAt"].replace("Z", "+00:00")).timestamp()
        left = expiry - time.time()
        assert 80 < left <= 91
        time.sleep(left - 3)
        assert call(hb, rotation, new) == switched
        assert one("agent", "work")["route"] == online["route"]
        time.sleep(max(0, expiry - time.time() + .3))
        assert one("agent", "work")["route"] is None
        assert not call("Query", {"resource": "profile", "filter": {"agent": "work"}}, bob)["items"]
        call(hb, s.signed(new, 3, fourth, key4), new, "LEASE_EXPIRED")
    reconnect = call(hb, s.signed(new, 3, fourth, key4, route=route()), new)
    assert reconnect["bindingVersion"] > switched["bindingVersion"]
    exit_request = s.signed(new, 4, fourth, key4, method=close)
    for _ in range(2):
        assert call(close, exit_request, new) == {"agents": []}
    assert one("agent", "work")["route"] is None
    assert history("work", fourth)[0]["status"] == "retired"
    pending = s.login("alice")
    edit("user", "alice", {"enabled": False})
    call(close, {}, pending, "UNAUTHENTICATED")
    call("Query", {"resource": "user"}, me, "UNAUTHENTICATED")
    edit("user", "alice", {"enabled": True})
    prior = s.login("alice")
    call(hb, {**online, "publicKeys": [s.key()[1]]}, prior)
    takeover = s.login("alice")
    call(hb, {**online, "publicKeys": [s.key()[1]]}, takeover)
    call(hb, online, prior, "BINDING_REPLACED")
    target = {"resource": "user", "filter": {"username": "alice"}, "revision": one("user", "alice")["revision"]}
    call("Delete", target, admin, "HAS_CHILDREN")
    target["cascade"] = True
    assert call("Delete", target, admin)["userRevision"] == old["userRevision"]
    call("Delete", target, admin, "NOT_FOUND")
    call("Query", {"resource": "user"}, takeover, "UNAUTHENTICATED")
    assert history("work", kid)[0]["status"] == "revoked"
    call("Create", first, admin, "REVISION_CONFLICT", rid=1)
    reopened = call("Create", {"resource": "user", "data": {
        "username": "alice", "password": s.password}}, admin)
    assert reopened["userRevision"] != old["userRevision"]
    call("Delete", target, admin, "REVISION_CONFLICT")
    assert not history("work", kid, s.manage("alice"))
    assert call(close, {}, bob) == {"closed": True}
    call("Query", {"resource": "user"}, bob, "UNAUTHENTICATED")
    s.stop()
    s.config["discovery"]["modelDir"] = "missing-model"
    s.start()
    call("Query", {"resource": "profile", "text": "信贷"}, admin, "SEMANTIC_UNAVAILABLE")
    assert call("Query", {"resource": "profile", "text": "", "filter": {"agent": "other"}}, admin)["items"]
    with sqlite3.connect(s.db) as db:
        db.execute("CREATE TRIGGER inject BEFORE INSERT ON profiles BEGIN SELECT RAISE(ABORT,'test'); END")
    fault = {"resource": "user", "data": {"username": "fault", "password": s.password,
             "agent": {"name": "fault-agent", "profile": {"name": "rollback"}}}}
    call("Create", fault, admin, "INTERNAL_ERROR", rid=89)
    assert not call("Query", {"resource": "user", "filter": {"username": "fault"}}, admin)["items"]
    with sqlite3.connect(s.db) as db:
        db.execute("DROP TRIGGER inject")
    call("Create", fault, admin, rid=89)
    call(close, {}, admin)
    s.stop()
    with sqlite3.connect(s.db) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert s.password not in "\n".join(db.iterdump())
    assert CALLS == set(METHODS)
    print(f"PASS {COUNT} RPC responses, {len(CALLS)} methods, real lease clock={clock}, errors={sorted(ERRORS)}")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--model", type=Path, default=ROOT / "models/zh-static-v1")
    parser.add_argument("--lease-clock", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="opa-v3-") as tmp:
        service = Service(args.binary, Path(tmp), args.model.resolve())
        try:
            suite(service, args.lease_clock)
        finally:
            service.stop()
