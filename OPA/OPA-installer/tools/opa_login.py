"""Initialize an OPA binding on the local Gateway using a signed registry session."""
import argparse
import asyncio
from getpass import getpass
import json
import ssl
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from websockets.legacy.client import connect


async def login(account, password, registry, ca_file, tui_port, replace=False):
    url = urlsplit(registry)
    if url.hostname == "opa-ioa.com" or url.path.rstrip("/").endswith("/opa/v1/center"):
        raise ValueError("opa_login.py uses the legacy REST login protocol")
    if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
        raise ValueError("Expected an HTTPS organization center")
    async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=ca_file),
                                 trust_env=False, timeout=15) as client:
        response = await client.post(registry.rstrip("/") + "/opa/v1/sessions",
                                     json={"username": account, "password": password, "purpose": "binding"})
        response.raise_for_status()
        token = response.json()["accessToken"]
    request = uuid4().hex
    async with asyncio.timeout(50):
        async with connect(f"ws://127.0.0.1:{tui_port}/tui") as socket:
            await socket.send(json.dumps({
                "type": "req", "id": request, "method": "opa.session.bind",
                "params": {"accessToken": token, "publishBinding": True, "replaceBinding": replace},
            }))
            async for raw in socket:
                result = json.loads(raw)
                if result.get("id") != request:
                    continue
                if not result.get("ok"):
                    error = result.get("error")
                    code = result.get("code") or (error.get("code") if isinstance(error, dict) else None)
                    raise RuntimeError(f"Gateway binding failed: {code or 'unknown'}")
                if result["payload"]["username"] != account:
                    raise RuntimeError("Unexpected Gateway account")
                return result["payload"]["bindingVersion"]
    raise RuntimeError("Gateway disconnected before binding")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--ca-file")
    parser.add_argument("--tui-port", type=int, required=True)
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args()
    version = asyncio.run(login(args.account, getpass("Organization password: "), args.registry,
                                args.ca_file, args.tui_port, args.replace))
    print(f"{args.account} binding version {version}")
