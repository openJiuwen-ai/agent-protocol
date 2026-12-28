"""Exercise a running OPA-relay using only routes owned by this check."""

import argparse
import asyncio
import http.client
import re
import ssl
from contextlib import AsyncExitStack, closing
from urllib.parse import urlsplit

from websockets.exceptions import InvalidStatus
from websockets.asyncio.client import connect


async def check_relay(url: str, ca: str | None = None) -> None:
    target = urlsplit(url)
    if (target.scheme != "wss" or not target.hostname or target.port == 0
            or target.username is not None or target.password is not None
            or target.path != "/opa/v1/relay" or target.query or target.fragment):
        raise ValueError("Provide a wss:// URL ending in /opa/v1/relay without credentials, query or fragment")
    tls = ssl.create_default_context(cafile=ca)
    path = target.path

    async def subscribe(stack, uri=url, **kwargs):
        peer = await stack.enter_async_context(connect(
            uri, ssl=tls, open_timeout=5, close_timeout=3, proxy=None, **kwargs
        ))
        routes = peer.response.headers.get_all("OPA-Route")
        if len(routes) != 1 or not re.fullmatch(r"r-[0-9a-f]{32}", routes[0]):
            raise AssertionError(f"Invalid upgrade OPA-Route: {routes!r}")
        return peer, routes[0]

    def request(method, endpoint, status, body=None, headers=None):
        conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=5, context=tls)
        with closing(conn):
            conn.request(method, endpoint, body=body, headers=headers or {})
            response = conn.getresponse()
            detail = response.read()
            if response.status != status or response.getheader("OPA-Route") is not None:
                raise AssertionError(f"{method} {endpoint} expected {status}, got "
                                     f"{response.status} {response.headers!s} {detail[:160]!r}")
            if status == 405 and response.getheader("Allow") != ("GET" if endpoint == path else "POST"):
                raise AssertionError(f"Unexpected Allow header for {endpoint}")

    def publish(route, payload, status):
        request("POST", f"{path}/{route}", status, payload.encode("utf-8"),
                {"Content-Type": "application/json"})

    async with AsyncExitStack() as stack:
        alice, a = await subscribe(stack)
        bob, b = await subscribe(stack)
        if a == b:
            raise AssertionError("Concurrent subscriptions got the same route")
        # Neither a query nor a request header can select someone else's subscription.
        observer, c = await subscribe(stack, f"{url}?opa-route={b}", additional_headers={"OPA-Route": b})
        if c in (a, b):
            raise AssertionError("Caller-supplied route overrode the assigned route")

        payload = '{ "opa-route": "' + b + '/bob/team", "sample": ["你好", null, 42] }\n'
        request("POST", f"{path}/{b}", 201, payload.encode("utf-8"),
                {"Content-Type": "application/json; charset=utf-8"})
        if await asyncio.wait_for(bob.recv(), 5) != payload:
            raise AssertionError("Payload text changed in transit")
        for other in (alice, observer):
            try:
                await asyncio.wait_for(other.recv(), 0.2)
            except asyncio.TimeoutError:
                continue
            raise AssertionError("A different subscriber received Bob's message")
        reply = '"收到"'
        request("POST", f"{path}/{a}", 201, reply.encode("utf-8"),
                {"Content-Type": 'application/json; charset="utf-8"', "Content-Encoding": "identity"})
        if await asyncio.wait_for(alice.recv(), 5) != reply:
            raise AssertionError("Reverse publication was lost or changed")

        boundary = '"' + "Z" * (1024 * 1024 - 2) + '"'
        publish(b, boundary, 201)
        if await asyncio.wait_for(bob.recv(), 5) != boundary:
            raise AssertionError("A message at the size limit was lost or changed")

        endpoint = f"{path}/{b}"
        for method in ("GET", "DELETE"):
            request(method, endpoint, 405)
        request("GET", path, 400)
        upgrade = {"Upgrade": "websocket", "Connection": "Upgrade",
                   "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version": "13"}
        for key, value in (("Sec-WebSocket-Key", "invalid"), ("Sec-WebSocket-Version", "8")):
            request("GET", path, 400, headers={**upgrade, key: value})
        request("POST", path, 405)
        request("POST", f"{path}/invalid", 404)
        request("POST", f"{path}/{b.upper()}", 404)
        request("POST", endpoint, 415, b"{}", {"Content-Type": "text/plain"})
        request("POST", endpoint, 415, b"{}", {"Content-Type": "application/json; charset=gbk"})
        request("POST", endpoint, 415, b"{}", {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        request("POST", endpoint, 413, b"x" * (1024 * 1024 + 1), {"Content-Type": "application/json"})

        try:
            await subscribe(stack, subprotocols=["ws+meta.nchan"])
        except InvalidStatus as rejected:
            if rejected.response.status_code != 400 or "OPA-Route" in rejected.response.headers:
                raise
        else:
            raise AssertionError("Unexpected subscription with Nchan metadata protocol")

        await bob.close()
        fresh, next_b = await subscribe(stack)
        if next_b in (a, b, c):
            raise AssertionError("Reconnect reused an existing route")
        publish(b, '"stale"', 202)
        publish(next_b, '"fresh"', 201)
        if await asyncio.wait_for(fresh.recv(), 5) != '"fresh"':
            raise AssertionError("Reconnect did not isolate the new route")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="wss:// URL ending with /opa/v1/relay")
    parser.add_argument("--ca", help="Trusted server CA in PEM format")
    args = parser.parse_args()
    asyncio.run(check_relay(args.url, args.ca))
    print("PASS: connection routes, directed delivery, reverse publication, HTTP errors, reconnect")
