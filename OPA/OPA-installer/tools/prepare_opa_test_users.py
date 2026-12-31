"""Bring the Alice and Bob test agents online with registry binding version 1."""

import argparse
import asyncio
from base64 import urlsafe_b64encode
from getpass import getpass
import json
import os
from pathlib import Path
import ssl
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import websockets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


USERS = ("alice", "bob")
PASSWORD = "123456"


def request(client, method, path, expected, **kwargs):
    response = client.request(method, path, **kwargs)
    if response.status_code not in expected:
        raise RuntimeError(f"{method} {path}: HTTP {response.status_code}")
    return response


def save(path, data):
    temporary = path.with_name(f".{path.name}.{uuid4().hex}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def public_key(directory, user):
    path = directory / f"{user}.pem"
    if path.exists():
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    else:
        key = Ed25519PrivateKey.generate()
        save(path, key.private_bytes(serialization.Encoding.PEM,
                                     serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    encoded = urlsafe_b64encode(der).decode().rstrip("=")
    save(directory / f"{user}.pub", encoded.encode() + b"\n")
    return encoded


def card(client, user):
    response = request(client, "GET", "/ard/v1/agents", {200},
                       params={"filter": f"displayName = '{user}'"})
    items = response.json()["items"]
    return items[0]["data"] if items else None


def login(client, user):
    response = request(client, "POST", "/opa/v1/sessions", {200},
                       json={"username": user, "password": PASSWORD, "purpose": "binding"})
    return response.json()["accessToken"], response.headers.get("OPA-Binding-Version")


def provision(client, missing, reset):
    password = os.environ.get("OPA_TEST_ADMIN_PASSWORD") or getpass("Registry admin password: ")
    headers = {"Origin": str(client.base_url).rstrip("/")}
    request(client, "POST", "/opa/v1/sessions", {204}, headers=headers,
            json={"username": "admin", "password": password, "purpose": "management"})
    if reset:
        for user in USERS:
            request(client, "DELETE", f"/opa/v1/members/{user}", {204, 404}, headers=headers)
    for user in USERS if reset else missing:
        request(client, "POST", "/opa/v1/members", {201}, headers=headers,
                json={"agentCard": {"name": user}, "initialPassword": PASSWORD})


async def bind_gateway(ws, user, token, binding=None):
    req_id = uuid4().hex
    params = {"accessToken": token}
    if binding is not None:
        params.update({key: binding[key] for key in ("leaseToken", "bindingVersion", "heartbeatEnabled", "supportedInterfaces", "messagePublicKey")})
    await ws.send(json.dumps({"type": "req", "id": req_id, "method": "opa.session.bind",
                              "params": params}))
    async with asyncio.timeout(15):
        while True:
            frame = json.loads(await ws.recv())
            if frame.get("type") == "res" and frame.get("id") == req_id:
                if frame.get("ok") and frame.get("payload", {}).get("username") == user:
                    return
                raise RuntimeError(f"Gateway rejected OPA credentials for {user}")


async def prepare(args, client):
    cards = {user: card(client, user) for user in USERS}
    missing = [user for user, data in cards.items() if data is None]
    sessions = {user: login(client, user) for user in USERS if user not in missing}
    if int(websockets.__version__.split(".")[0]) >= 15:
        ws_options = {"proxy": None}
    else:
        ws_options = {}
    async with websockets.connect(args.gateway_ws, **ws_options) as ws:
        # Verify Gateway readiness before using any administrative endpoint.
        for user, (token, _) in sessions.items():
            await bind_gateway(ws, user, token)

        args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        keys = {user: public_key(args.state_dir, user) for user in USERS}
        interfaces = {
            user: [{"url": getattr(args, f"{user}_a2a_url"), "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0"}]
            for user in USERS
        }
        for user in USERS:
            tenant = getattr(args, f"{user}_tenant")
            if tenant:
                interfaces[user][0]["tenant"] = tenant
        cached = {}
        for user, (_, version) in sessions.items():
            file = args.state_dir / f"{user}.lease.json"
            data = cards[user]
            extensions = data.get("capabilities", {}).get("extensions", [])
            if (version == "1" and file.exists()
                    and data.get("supportedInterfaces") == interfaces[user]
                    and any(ext.get("params", {}).get("messagePublicKey") == keys[user]
                            for ext in extensions)):
                state = json.loads(file.read_text(encoding="utf-8"))
                if (state.get("registry") == args.registry
                        and state.get("publicKey") == keys[user]
                        and state.get("bindingVersion") == 1
                        and state.get("leaseToken")):
                    state.update(supportedInterfaces=interfaces[user], messagePublicKey=keys[user])
                    cached[user] = state

        # A fresh publication increments any existing version, even after lease closure.
        reset = any(version is not None and user not in cached
                    for user, (_, version) in sessions.items())
        if reset and not args.reset_test_users:
            raise RuntimeError("Publishing V1 requires recreating Alice and Bob. "
                               "Rerun with --reset-test-users to authorize the reset.")
        if reset or missing:
            provision(client, missing, reset)
            for user in USERS if reset else missing:
                sessions[user] = login(client, user)
                await bind_gateway(ws, user, sessions[user][0])
            if reset:
                cached.clear()

        for user in USERS:
            token, version = sessions[user]
            if user in cached:
                await bind_gateway(ws, user, token, cached[user])
                print(f"{user}: V1 online (existing lease)", flush=True)
                continue
            if version is not None:
                raise RuntimeError(f"{user}: expected a fresh account before publication")
            result = request(client, "POST", "/opa/v1/me/bindings", {200, 201},
                             headers={"Authorization": f"Bearer {token}", "Idempotency-Key": uuid4().hex},
                             json={"messagePublicKey": keys[user], "supportedInterfaces": interfaces[user],
                                   "issueLeaseToken": True}).json()
            if result.get("bindingVersion") != 1 or not result.get("leaseToken"):
                raise RuntimeError(f"{user}: registry did not return a V1 lease")
            result.update(registry=args.registry, publicKey=keys[user],
                          supportedInterfaces=interfaces[user], messagePublicKey=keys[user])
            save(args.state_dir / f"{user}.lease.json", json.dumps(result).encode())
            await bind_gateway(ws, user, token, result)
            cached[user] = result
            print(f"{user}: V1 online", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True, help="Explicit legacy REST test origin")
    parser.add_argument("--ca", help="Registry TLS CA PEM file")
    parser.add_argument("--gateway-ws", required=True, help="Gateway WebSocket URL ending in /tui")
    parser.add_argument("--alice-a2a-url", required=True)
    parser.add_argument("--bob-a2a-url", required=True)
    parser.add_argument("--alice-tenant", help="Alice's tenant for a shared A2A endpoint")
    parser.add_argument("--bob-tenant", help="Bob's tenant for a shared A2A endpoint")
    parser.add_argument("--state-dir", type=Path, default=Path(".local-home/opa-test-users"))
    parser.add_argument("--reset-test-users", action="store_true",
                        help="Allow deleting and recreating Alice and Bob when necessary for V1")
    args = parser.parse_args()
    args.registry = args.registry.rstrip("/")
    origin = urlsplit(args.registry)
    if origin.hostname == "opa-ioa.com" or origin.path.endswith("/opa/v1/center"):
        parser.error("This provisioning script requires a legacy REST test origin")
    for url in (args.alice_a2a_url, args.bob_a2a_url):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            parser.error("A2A URLs must be absolute HTTPS URLs without credentials")
    if (args.alice_a2a_url == args.bob_a2a_url
            and (not args.alice_tenant or not args.bob_tenant or args.alice_tenant == args.bob_tenant)):
        parser.error("A shared A2A URL requires distinct Alice and Bob tenants")
    tls = ssl.create_default_context(cafile=args.ca)
    with httpx.Client(base_url=args.registry, verify=tls, trust_env=False, timeout=10) as client:
        asyncio.run(prepare(args, client))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, TimeoutError, httpx.HTTPError, websockets.WebSocketException) as exc:
        raise SystemExit(f"Preparation failed: {exc}") from None
