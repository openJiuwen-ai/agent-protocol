"""Two test peers, a real HTTPS Center and a real WSS/HTTPS Nchan endpoint.

Requires Python 3.11+, cryptography, httpx, jsonschema and websockets 16.
Pass --self-register to create and delete disposable users, or supply a UTF-8
JSON array of two {username,password,agent,profile} objects on stdin. Use only
dedicated accounts: the first publication takes over the selected agent. Each
profile must be public and enabled, and the second must opt into semantic search
for 负责北京海淀区信贷业务. No administrative session or local state is used.
"""

import argparse
import base64
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import secrets
from pathlib import Path
from jsonschema import Draft202012Validator
import ssl
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
from websockets.sync.client import connect


FRAMES = Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[2] / "OPA-relay/docs/frame.schema.json").read_text(encoding="utf-8")))


def check(ok, message):
    if not ok:
        raise AssertionError(message)


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unb64(text):
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    check(b64(raw) == text, "noncanonical base64url")
    return raw


def encode(value):
    # Our fixtures have ASCII keys and safe integers, never floating point.
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def signing_bytes(label, value):
    return label.encode() + b"\n" + encode(value)


def stamp(seconds=0):
    dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def verify(label, body, keys):
    sig = body["sig"]
    check(sig["alg"] == "EdDSA", "wrong algorithm")
    selected = [k["publicKey"] for k in keys if k["kid"] == sig["kid"]]
    check(len(selected) == 1, "ambiguous or missing signing key")
    key = serialization.load_der_public_key(unb64(selected[0]))
    signed = dict(body, sig={"kid": sig["kid"], "alg": sig["alg"]})
    key.verify(unb64(sig["value"]), signing_bytes(label, signed))


class StaleBinding(Exception):
    """A still-open socket may receive a frame for a superseded binding."""


class Peer:
    def __init__(self, account, args, client):
        self.username = account["username"].lower()
        self.agent = account["agent"]
        self.profile = account["profile"]
        self.address = self.agent + "/jiuwen@" + args.domain
        self.owner = self.username + "@" + args.domain
        self.url = args.url
        self.relay = args.relay
        self.client = client
        self.token = None
        self.seq = 1
        self.key = Ed25519PrivateKey.generate()
        self.public = b64(self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))

    def rpc(self, method, params):
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        rpc_id = str(uuid4())
        response = self.client.post(self.url, headers=headers, json={
            "jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params})
        check(response.status_code == 200, f"{method} HTTP {response.status_code}")
        body = response.json()
        check(body["id"] == rpc_id and body["jsonrpc"] == "2.0", "unexpected RPC response")
        if "error" in body:
            raise RuntimeError(f"{method} failed: " + body["error"]["data"]["errorCode"])
        return body["result"]

    def control_params(self, method, **params):
        params["seq"] = self.seq
        if self.seq > 1:
            header = {"kid": self.kid, "alg": "EdDSA"}
            signed = {"aud": self.url, "method": method, "params": params, "sig": header,
                      "tokenHash": "sha256:" + hashlib.sha256(self.token.encode()).hexdigest()}
            params["sig"] = dict(header, value=b64(self.key.sign(signing_bytes("OPA3-CONTROL", signed))))
        return params

    def control(self, method, **params):
        result = self.rpc(method, self.control_params(method, **params))
        self.apply_control(method, result)

    def apply_control(self, method, result):
        self.seq += 1
        if method == "CloseSession":
            check(result["agents"] == [], "exit left active agents")
            return
        check(result["agents"] == [self.agent], "heartbeat lost ownership")
        self.kid, = result["kids"]
        self.version = result["bindingVersion"]

    def subscribe(self, stack, tls):
        ws = stack.enter_context(connect(
            self.relay, ssl=tls, proxy=None, open_timeout=8, close_timeout=3, max_size=1 << 20))
        route, = ws.response.headers.get_all("OPA-Route")
        check(re.fullmatch(r"r-[a-f0-9]{32}", route), "bad OPA-Route")
        self.ws, self.route = ws, route

    @contextmanager
    def online(self, password, tls):
        login = self.rpc("CreateSession", {"username": self.username, "password": password,
                                           "agents": [self.agent]})
        self.token = login["accessToken"]
        with ExitStack() as sockets:
            try:
                self.subscribe(sockets, tls)
                self.control("ReportHeartbeat", route=self.route, publicKeys=[self.public])
                yield sockets
            finally:
                if self.seq > 1:
                    self.control("CloseSession")
                else:
                    check(self.rpc("CloseSession", {})["agents"] == [], "cannot cancel pending login")

    @property
    def party(self):
        return {"agent": self.agent, "bindingVersion": self.version}

    def lookup(self, peer, *, profile, text=""):
        params = ({"resource": "profile", "filter": {"name": peer.profile}, "text": text}
                  if profile else {"resource": "agent", "filter": {"name": peer.agent}})
        if text:
            # Scope the semantic search to the fixture account in a shared registry.
            params["filter"] = {"username": peer.username}
        result = self.rpc("Query", params)
        check(len(result["items"]) == 1 and "nextCursor" not in result, "expected one visible item")
        row = result["items"][0]
        return self.check_row(row, peer, profile)

    def check_row(self, row, peer, profile):
        check(row["username"] == peer.username, "ownership mismatch")
        if profile:
            check(row["name"] == peer.profile and row["agent"] == peer.agent, "profile mismatch")
            if peer is self:
                check(row["enabled"] and row["visible"], "private or disabled source profile")
        else:
            check(row["name"] == peer.agent, "agent mismatch")
        check(row["route"] == peer.route and row["bindingVersion"] == peer.version,
              "registry does not point at fixture connection")
        check(row["keys"] == [{"kid": peer.kid, "publicKey": peer.public}], "key ring mismatch")
        check(datetime.fromisoformat(row["expiresAt"]) > datetime.now(timezone.utc), "lease expired")
        return row

    def sign(self, label, body):
        body["sig"] = {"alg": "EdDSA", "kid": self.kid}
        body["sig"]["value"] = b64(self.key.sign(signing_bytes(label, body)))
        return body

    def frame(self, recipient, payload):
        return self.sign("OPA3-FRAME", {
            "v": 3, "frameId": str(uuid4()), "issuedAt": stamp(), "from": self.party,
            "to": recipient.party, "payload": payload})

    def message(self, recipient, card, task, *, reply_to=None, text=None):
        msg = {"opa": "2.0", "id": "msg_" + uuid4().hex, "cardName": card, **task, "seq": 1,
               "from": {"agent": self.address, "owner": self.owner}, "to": recipient.address,
               "created_at": stamp(), "valid_until": stamp(300)}
        if reply_to:
            msg.update(kind="reply", reply_to=reply_to, parts=[{"type": "text", "text": "请带上续贷申请表。"}])
        else:
            msg.update(kind="request", origin="owner", task_deadline=msg["valid_until"],
                       parts=[{"type": "text", "text": "明天能一起核对续贷材料吗？"}])
        if text is not None:
            msg["parts"][0]["text"] = text
        return self.sign("OPA3-MESSAGE", msg)

    def deliver(self, frame, route, ws):
        error = next(FRAMES.iter_errors(frame), None)
        if error:
            raise AssertionError(("invalid wire frame", error.json_path, error.validator))
        raw = encode(frame)
        published = self.client.post("https:" + self.relay[4:] + "/" + route, content=raw,
                                     headers={"Content-Type": "application/json"})
        check(published.status_code == 201, f"publish HTTP {published.status_code}")
        text = ws.recv(timeout=8)
        check(isinstance(text, str) and text.encode() == raw, "WSS payload was not transparent")
        return json.loads(text)

    def accept(self, source, frame, *, request):
        # Verify with the receiver's own token, never using cached sender data.
        local = self.lookup(self, profile=request)
        remote = self.lookup(source, profile=not request)
        return self.verify_delivery(source, frame, local, remote, request)

    def verify_delivery(self, source, frame, local, remote, request):
        if (frame["to"] != {"agent": self.agent, "bindingVersion": local["bindingVersion"]}
                or frame["from"] != {"agent": source.agent, "bindingVersion": remote["bindingVersion"]}):
            raise StaleBinding
        verify("OPA3-FRAME", frame, remote["keys"])
        payload = frame["payload"]
        if "params" in payload:
            message = payload["params"]["message"]
            verify("OPA3-MESSAGE", message, remote["keys"])
            check(message["cardName"] == (self if request else source).profile, "wrong conversation card")
            check(message["from"] == {"agent": source.address, "owner": source.owner}
                  and message["to"] == self.address, "wrong message endpoints")
        return payload, remote["route"]


def exchange(a, b, sockets, tls):
    selected = a.lookup(b, profile=True, text="负责北京海淀区信贷业务")
    a.lookup(a, profile=True)
    task = {"conversation_id": "cnv_" + uuid4().hex, "task": "tsk_" + uuid4().hex}
    message = a.message(b, selected["name"], task)
    payload = {"jsonrpc": "2.0", "id": str(uuid4()), "method": "opa.send", "params": {"message": message}}
    request = a.frame(b, payload)
    accepted, route = b.accept(a, a.deliver(request, selected["route"], b.ws), request=True)
    received = accepted["params"]["message"]
    receipt = b.frame(a, {"jsonrpc": "2.0", "id": accepted["id"], "result": {
        "type": "receipt", "request_message_id": received["id"], "receipt": "accepted",
        "task_state": "submitted"}})
    ack, _ = a.accept(b, b.deliver(receipt, route, a.ws), request=False)
    check(ack["id"] == payload["id"] and ack["result"]["request_message_id"] == message["id"],
          "receipt correlation failed")
    b.lookup(b, profile=True)
    reply_route = b.lookup(a, profile=False)["route"]
    reply = b.message(a, b.profile, task, reply_to=received["id"])
    event = b.frame(a, {"jsonrpc": "2.0", "method": "opa.event", "params": {
        "type": "message", "peer_seq": 1, "message": reply}})
    got, _ = a.accept(b, b.deliver(event, reply_route, a.ws), request=False)
    answer = got["params"]["message"]
    check(answer["reply_to"] == message["id"] and all(answer[k] == v for k, v in task.items()),
          "reply correlation failed")

    altered = a.frame(b, payload)
    altered["payload"] = dict(payload, id="changed-after-signing")
    try:
        b.accept(a, a.deliver(altered, b.route, b.ws), request=True)
    except InvalidSignature:
        pass
    else:
        raise AssertionError("tampered frame accepted")

    # Keep the old WSS subscribed: status 201 alone cannot authorize delivery.
    old_socket, old_route, old_version = b.ws, b.route, b.version
    stale = a.frame(b, payload)
    b.subscribe(sockets, tls)
    b.control("ReportHeartbeat", route=b.route)
    check(old_route != b.route and b.version > old_version, "reconnect did not replace the binding")
    try:
        b.accept(a, a.deliver(stale, old_route, old_socket), request=True)
    except StaleBinding:
        pass
    else:
        raise AssertionError("old binding accepted")
    fresh = a.lookup(b, profile=True)
    b.accept(a, a.deliver(a.frame(b, payload), fresh["route"], b.ws), request=True)


@contextmanager
def disposable(args, tls):
    """Exercise open enrollment and never delete a different account incarnation."""
    name = "qa-" + uuid4().hex[:16]
    user = {"username":name,"password":secrets.token_urlsafe(32),"agent":name,"profile":name}

    # Separate HTTP clients prevent cookies from spilling into business sessions.
    with httpx.Client(verify=tls, trust_env=False, timeout=12) as client:
        def rpc(method, params, expected=None):
            packet = client.post(args.url, json={"jsonrpc":"2.0","method":method,
                                  "params":params,"id":uuid4().hex}).raise_for_status().json()
            actual = packet.get("error",{}).get("data",{}).get("errorCode")
            check(actual == expected, f"{method} returned {actual}, expected {expected}")
            return packet.get("result")
        credentials = {k:user[k] for k in ("username","password")}
        created = rpc("Create",{"resource":"user","data":{**credentials,"agent":{"name":name,
                      "profile":{"name":name,"description":"负责北京海淀区信贷业务"}}}})
        check(not client.cookies, "registration unexpectedly issued a session")
        target = {"resource":"user","filter":{"username":name}}
        try:
            rpc("CreateSession", {**credentials,"purpose":"management"})
            owner, = rpc("Query",target)["items"]
            check(len(owner["permissions"]) == 14 and owner["defaultAgent"] == name, "open defaults")
            rpc("Update", {**target,"revision":owner["revision"],"patch":{"role":"admin"}}, "FORBIDDEN")
            rpc("Create", {"resource":"agent","data":{"name":name+"-other","username":name,
                 "userRevision":created["userRevision"]}}, "FORBIDDEN")
            secondary = rpc("Create", {"resource":"profile","data":{"agent":name,"name":name+"-second"}})
            rpc("Delete", {"resource":"profile","filter":{"name":secondary["name"]},
                           "revision":secondary["revision"]})
            yield user
        finally:
            current, = rpc("Query", target)["items"]
            check(current["userRevision"] == created["userRevision"], "account was replaced")
            rpc("Delete",{**target,"revision":current["revision"], "cascade":True,
                          "currentPassword":user["password"]})
            check(not client.cookies, "self-deletion did not clear the cookie")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--relay", required=True)
    parser.add_argument("--ca", required=True)
    parser.add_argument("--domain")
    parser.add_argument("--self-register", action="store_true",
                        help="use a pair of temporary accounts on an open test Center")
    args = parser.parse_args()
    for endpoint, scheme, path in [(args.url, "https", "/opa/v1/center"),
                                   (args.relay, "wss", "/opa/v1/relay")]:
        target = urlsplit(endpoint)
        check(target.scheme == scheme and target.hostname and target.path == path
              and not (target.query or target.fragment or target.username or target.password),
              "expected trusted endpoint without query, fragment or credentials")
    args.domain = args.domain or urlsplit(args.url).hostname
    tls = ssl.create_default_context(cafile=args.ca)
    with ExitStack() as resources, httpx.Client(verify=tls, trust_env=False, timeout=8) as client:
        if args.self_register:
            left, right = [resources.enter_context(disposable(args, tls)) for _ in range(2)]
        else:
            left, right = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        a, b = Peer(left, args, client), Peer(right, args, client)
        check(a.username != b.username, "use distinct test accounts")
        with a.online(left["password"], tls):
            with b.online(right["password"], tls) as sockets:
                exchange(a, b, sockets, tls)
            result = a.rpc("Query", {"resource": "profile", "filter": {"name": b.profile}})
            check(result == {"items": []}, "closed profile still discoverable")
    print("PASS: semantic profile lookup, signed request/receipt/reply, tamper rejection, "
          "stale WSS rejection, reconnect, signed logout and offline filtering")


if __name__ == "__main__":
    main()
