"""Single-flight HTTP/1.1 driver for the two local TLS benchmark endpoints."""
import asyncio
from contextlib import suppress
import json as codec
import re
import ssl
from typing import NamedTuple

URL = re.compile(r"https://localhost:([1-9][0-9]{0,4})(/[^\x00-\x20#\x7f]*)?")


class Response(NamedTuple):
    status_code: int
    content: bytes

    def json(self):
        return codec.loads(self.content)


async def read_response(reader):
    head = await reader.readuntil(b"\r\n\r\n")
    status, *lines = head[:-4].split(b"\r\n")
    code = int(status.split()[1])
    headers = {k.lower(): v.strip().lower() for k, v in (line.split(b":", 1) for line in lines)}
    if b"transfer-encoding" in headers:
        if headers[b"transfer-encoding"] != b"chunked" or b"content-length" in headers:
            raise ValueError("unexpected transfer encoding")
        chunks = []
        while True:
            size = int((await reader.readuntil(b"\r\n")).partition(b";")[0], 16)
            if size == 0:
                while await reader.readuntil(b"\r\n") != b"\r\n":
                    pass
                break
            chunks.append(await reader.readexactly(size))
            if await reader.readexactly(2) != b"\r\n":
                raise ValueError("invalid chunk terminator")
        body = b"".join(chunks)
    elif code in (204, 304):
        body = b""
    else:
        body = await reader.readexactly(int(headers[b"content-length"]))
    return Response(code, body), b"close" in headers.get(b"connection", b"")


class LocalHTTP:
    def __init__(self, tls):
        if not tls.check_hostname or tls.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("TLS verification is required")
        self.tls = tls
        self.lock = asyncio.Lock()
        self.connections = {}

    async def post(self, url, *, json=None, content=None, headers=None):
        match = URL.fullmatch(url)
        if not match or not 1 <= (port := int(match[1])) <= 65535:
            raise ValueError("expected https://localhost:port")
        fields = {k.lower(): v for k, v in (headers or {}).items()}
        if json is not None:
            content = codec.dumps(json, separators=(",", ":"), ensure_ascii=False).encode()
            fields.setdefault("content-type", "application/json")
        body = content or b""
        if isinstance(body, str):
            body = body.encode()
        fields.update({"host": f"localhost:{port}", "content-length": str(len(body))})
        if "transfer-encoding" in fields or any(not re.fullmatch("[a-z0-9-]+", k) or "\r" in v or "\n" in v
                                                for k, v in fields.items()):
            raise ValueError("invalid header")
        head = f"POST {match[2] or '/'} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields.items())
        packet = head.encode("ascii") + b"\r\n" + body
        async with self.lock:
            reader, writer = self.connections.pop(port, (None, None))
            if writer is None or writer.is_closing() or reader.at_eof():
                if writer is not None:
                    writer.close()
                reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=self.tls,
                                                               server_hostname="localhost")
            try:
                writer.write(packet)
                await writer.drain()
                response, close = await read_response(reader)
            except BaseException:
                writer.close()  # A failed or cancelled POST could already have been delivered.
                raise
            if close:
                writer.close()
            else:
                self.connections[port] = reader, writer
            return response

    async def aclose(self):
        async with self.lock:
            for _, writer in self.connections.values():
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
            self.connections.clear()
