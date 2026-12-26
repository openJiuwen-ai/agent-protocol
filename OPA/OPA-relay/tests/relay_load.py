"""Batch TLS deliveries to a disposable loopback Nginx + Nchan. Python 3.11+."""

import argparse
import asyncio
import base64
from contextlib import ExitStack
import hashlib
import math
import re
import secrets
import ssl
from time import perf_counter


async def headers(reader, expected):
    status, *lines = (await reader.readuntil(b"\r\n\r\n")).splitlines()
    if status.split()[1] != expected:
        raise RuntimeError(f"expected HTTP {expected.decode()}, got {status!r}")
    return [(line.split(b":", 1)[0].lower(), line.split(b":", 1)[1].strip())
            for line in lines if line]


async def ack(reader):
    fields = dict(await headers(reader, b"201"))
    if fields.get(b"transfer-encoding", b"").lower() == b"chunked":
        while size := int((await reader.readline()).split(b";", 1)[0], 16):
            await reader.readexactly(size + 2)
        await reader.readuntil(b"\r\n")
    elif b"content-length" in fields:
        await reader.readexactly(int(fields[b"content-length"]))
    else:
        raise RuntimeError("expected a reusable, length-delimited HTTP/1.1 response")


async def receive(reader, writer):
    # This fixture sends only tiny, uncompressed text frames. Answer Nchan pings.
    while True:
        opcode, size = await reader.readexactly(2)
        if size > 125 or opcode not in (0x81, 0x89):
            raise RuntimeError(f"unexpected WebSocket frame {opcode:#x}, {size=}")
        data = await reader.readexactly(size)
        if opcode == 0x81:
            return data, perf_counter()
        mask = secrets.token_bytes(4)
        writer.write(bytes([0x8A, 128 | size]) + mask
                     + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        await writer.drain()


async def bench(args):
    tls = ssl.create_default_context(cafile=args.ca)
    host = f"127.0.0.1:{args.port}".encode()
    limit = asyncio.Semaphore(16)
    routes = set()

    async def connect():
        pair = await asyncio.open_connection("127.0.0.1", args.port, ssl=tls)
        stack.callback(pair[1].close)
        return pair

    async def subscribe():
        async with limit, asyncio.timeout(10):
            reader, writer = await connect()
            key = base64.b64encode(secrets.token_bytes(16))
            writer.write(b"GET /opa/v1/relay HTTP/1.1\r\nHost: " + host
                         + b"\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                           b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: " + key + b"\r\n\r\n")
            fields = await headers(reader, b"101")
            accept = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11",
                                  usedforsecurity=False).digest()
            if dict(fields).get(b"sec-websocket-accept") != base64.b64encode(accept):
                raise RuntimeError("invalid WebSocket handshake")
            route, = [v for k, v in fields if k == b"opa-route"]
            if not re.fullmatch(rb"r-[0-9a-f]{32}", route) or route in routes:
                raise RuntimeError("invalid or duplicate OPA-Route")
            routes.add(route)
            return route, (reader, writer), await connect()

    async def deliver(client, body):
        route, ws, (reader, writer) = client
        request = (b"POST /opa/v1/relay/" + route + b" HTTP/1.1\r\nHost: " + host
                   + b"\r\nContent-Type: application/json\r\nContent-Length: "
                   + str(len(body)).encode() + b"\r\n\r\n" + body)
        async with asyncio.timeout(10):
            start = perf_counter()
            writer.write(request)
            await writer.drain()
            (received, when), _ = await asyncio.gather(receive(*ws), ack(reader))
            if received != body:
                raise RuntimeError("wrong, duplicate or out-of-order delivery")
            return (when - start) * 1000

    with ExitStack() as stack:
        clients = await asyncio.gather(*(subscribe() for _ in range(args.clients)))
        print(f"wss={len(routes)} https={len(clients)}", flush=True)

        async def batch(n):
            return await asyncio.gather(*(deliver(c, f'"{n:08x}-{i:08x}"'.encode())
                                          for i, c in enumerate(clients)), return_exceptions=True)

        for result in await batch(0):
            if isinstance(result, BaseException):
                raise result
        times = []
        start = perf_counter()
        for n in range(1, args.rounds + 1):
            results = await batch(n)
            times.extend(t for t in results if isinstance(t, float))
            failed = next((e for e in results if isinstance(e, BaseException)), None)
            if failed:
                break
        elapsed = perf_counter() - start
        times.sort()
        print(f"success={len(times)}/{n * len(clients)} rounds={n}/{args.rounds} "
              f"elapsed={elapsed:.3f}s messages/s={len(times) / elapsed:.1f}", end=" ")
        print(" ".join(f"p{p}={times[math.ceil(len(times)*p/100)-1]:.2f}ms"
                       for p in (50, 95, 99) if times), flush=True)
        if failed:
            raise failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--ca", required=True, help="PEM certificate for the isolated loopback site")
    parser.add_argument("--clients", type=int, default=128)
    parser.add_argument("--rounds", type=int, default=20)
    args = parser.parse_args()
    if not (10000 <= args.port <= 65535 and 1 <= args.clients <= 512 and 1 <= args.rounds <= 1000):
        parser.error("use loopback port 10000..65535, clients 1..512, rounds 1..1000")
    asyncio.run(bench(args))
