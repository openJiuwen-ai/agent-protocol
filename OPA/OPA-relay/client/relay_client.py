"""Send and receive test messages through OPA-relay (Nginx + Nchan)."""

import argparse
import asyncio
from contextlib import AsyncExitStack, closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import time
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus


ROUTE = re.compile(r"r-[0-9a-f]{32}")
MAX_MESSAGE = 1024 * 1024


def log(text):
    print(text, file=sys.stderr, flush=True)


def tenant_route(tenant):
    if not isinstance(tenant, str):
        raise ValueError("Expected a complete reply or destination address")
    route, separator, instance = tenant.partition("/")
    if not ROUTE.fullmatch(route) or (separator and not instance):
        raise ValueError("Expected r-<32 hex digits> or a complete test tenant")
    return route


def relay_endpoint(url):
    target = urlsplit(url)
    if (target.scheme != "wss" or not target.hostname or target.port == 0
            or target.username is not None or target.password is not None
            or target.path != "/opa/v1/relay" or target.fragment or target.query):
        raise ValueError("Use a wss:// URL ending in /opa/v1/relay without credentials, query or fragment")
    return target


def publish(url, tls, tenant, message, reply_to=None):
    route = tenant_route(tenant)
    payload = {"opa-route": tenant, "message": message}
    if reply_to is not None:
        tenant_route(reply_to)
        payload["replyTo"] = reply_to
    body = json.dumps(payload, ensure_ascii=False).encode()
    if len(body) > MAX_MESSAGE:
        raise ValueError("UTF-8 request body exceeds 1 MiB")
    target = relay_endpoint(url)
    path = f"{target.path}/{route}"
    connection = http.client.HTTPSConnection(
        target.hostname, target.port, context=tls, timeout=10
    )
    with closing(connection):
        connection.request("POST", path, body, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            return response.status


class DirectConnection(connect):
    def process_redirect(self, exc):
        # A route issued by a redirected site isn't valid at our configured publisher.
        return exc


def subscribe(url, tls):
    relay_endpoint(url)
    return DirectConnection(url, ssl=tls, proxy=None, open_timeout=10, close_timeout=3, max_size=MAX_MESSAGE)


def connection_route(ws):
    routes = ws.response.headers.get_all("OPA-Route")
    if len(routes) != 1 or not ROUTE.fullmatch(routes[0]):
        raise RuntimeError("Relay returned an invalid OPA-Route")
    return routes[0]


def addressed_message(raw, tenant):
    if not isinstance(raw, str):
        return None
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if isinstance(body, dict) and body.get("opa-route") in (tenant, tenant_route(tenant)) and "message" in body:
        return body
    return None


async def send(args):
    tenant_route(args.tenant)
    tls = ssl.create_default_context(cafile=args.ca)
    async with AsyncExitStack() as stack:
        reply_to = args.reply_to
        if reply_to is None:
            ws = await stack.enter_async_context(subscribe(args.url, tls))
            reply_to = f"{connection_route(ws)}/test/return"
        status = await asyncio.to_thread(publish, args.url, tls, args.tenant, args.message, reply_to)
        print(json.dumps({"status": status, "tenant": args.tenant}), flush=True)
        if status == 202:
            log("No current subscriber. Look up the recipient's current tenant.")
            return 2
        if status != 201:
            raise RuntimeError(f"Relay rejected the request (HTTP {status})")
        if args.reply_to is None:
            try:
                async with asyncio.timeout(3):
                    async for raw in ws:
                        body = addressed_message(raw, reply_to)
                        if body is not None:
                            print(json.dumps({"reply": body["message"]}, ensure_ascii=False), flush=True)
                            break
            except (TimeoutError, ConnectionClosed):
                log("Published; no reply received on the temporary connection.")
        return 0


@contextmanager
def locked_state(directory):
    """Allow one receiver per state directory. The OS releases the lock on exit."""
    if directory is None:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "receiver.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Cannot lock {directory}; another receiver may be active") from exc
        route_file = directory / "route.json"
        route_file.unlink(missing_ok=True)
        try:
            yield
        finally:
            route_file.unlink(missing_ok=True)


def announce(url, route, tenant, directory):
    details = {"url": url, "route": route, "tenant": tenant, "pid": os.getpid()}
    line = json.dumps(details, ensure_ascii=False)
    if directory:
        fd, name = tempfile.mkstemp(dir=directory, prefix=".route-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(line + "\n")
            os.replace(name, directory / "route.json")
        finally:
            Path(name).unlink(missing_ok=True)
    log(line)


async def read_messages(ws, tenant, url, tls, auto_reply, binding=None):
    async for message in ws:
        if binding:
            await binding.wait_ready()
        if isinstance(message, str):
            print(json.dumps({"tenant": tenant, "raw": message}, ensure_ascii=False), flush=True)
            if auto_reply is None:
                continue
            body = addressed_message(message, tenant)
            if body is None or "replyTo" not in body:
                continue
            try:
                # Replies omit replyTo so receivers can never start a reply loop.
                status = await asyncio.to_thread(publish, url, tls, body["replyTo"], auto_reply)
                if status != 201:
                    log(f"Auto-reply was not delivered (HTTP {status})")
            except (OSError, ValueError, http.client.HTTPException) as exc:
                log(f"Auto-reply failed: {exc}")


async def serve_connection(reader_coro, binding):
    if binding is None:
        await reader_coro
        return
    reader = asyncio.create_task(reader_coro)
    maintenance = asyncio.create_task(binding.maintain())
    try:
        done, _ = await asyncio.wait((reader, maintenance), return_when=asyncio.FIRST_COMPLETED)
        if maintenance in done:
            maintenance.result()
        if reader in done:
            reader.result()
    finally:
        reader.cancel()
        maintenance.cancel()
        await asyncio.gather(reader, maintenance, return_exceptions=True)


async def receive(args):
    tls = ssl.create_default_context(cafile=args.ca)
    owner = args.username.lower() if args.username else "test"
    binding = None
    ownership_errors = ()

    async def withdraw(connected=None):
        nonlocal binding
        if binding:
            current, binding = binding, None
            try:
                await current.close(connected=connected)
            except OSError as exc:
                raise RuntimeError("Center exit unconfirmed; wait for lease expiry") from exc

    with locked_state(args.state):
        auto_reply = args.auto_reply
        if auto_reply is None and args.state:
            try:
                auto_reply = (args.state / "auto-reply.txt").read_text(encoding="utf-8-sig").rstrip("\r\n")
            except FileNotFoundError:
                pass
        if args.center:
            from center_binding import Binding, BindingLost
            binding = Binding(args.center, args.username, args.state, args.ca, args.agent)
            ownership_errors = (BindingLost,)
        try:
            if binding:
                await binding.login()
            delay = 1
            while True:
                started = time.monotonic()
                try:
                    async with subscribe(args.url, tls) as ws:
                        route = connection_route(ws)
                        tenant = f"{route}/{owner}/{args.instance}"

                        def connected():
                            return ws.close_code is None

                        try:
                            if binding:
                                await binding.publish(args.url, route, connected=connected)
                            announce(args.url, route, tenant, args.state)
                            reader = read_messages(ws, tenant, args.url, tls, auto_reply, binding)
                            await serve_connection(reader, binding)
                        except asyncio.CancelledError:
                            # Graceful shutdown withdraws the route before closing WSS.
                            await withdraw(connected)
                            raise
                        finally:
                            if args.state:
                                (args.state / "route.json").unlink(missing_ok=True)
                except ssl.SSLCertVerificationError:
                    raise
                except InvalidStatus as exc:
                    if exc.response.status_code not in (500, 502, 503, 504):
                        raise
                    log(f"Relay temporarily unavailable: {exc}")
                except (ConnectionClosed, OSError, http.client.HTTPException) as exc:
                    log(f"Connection interrupted: {exc}")
                # Ordinary network loss pauses heartbeats. Reuse the active
                # session and publish the next WSS route with its next sequence.
                if time.monotonic() - started >= 30:
                    delay = 1
                log(f"Reconnecting in {delay}s")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
        except ownership_errors:
            binding = None
            raise
        finally:
            await withdraw()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="wss://opa-ioa.com:9001/opa/v1/relay")
    parser.add_argument("--ca", help="Trusted server CA PEM (default: system trust store)")
    commands = parser.add_subparsers(dest="command", required=True)
    rx = commands.add_parser("receive", help="Listen until interrupted; received messages go to stdout")
    rx.add_argument("--state", type=Path, help="Optional directory for route.json and auto-reply.txt")
    rx.add_argument("--center", metavar="URL",
                    help="Center HTTPS origin or /opa/v1/center URL")
    rx.add_argument("--username", help="Center account name")
    rx.add_argument("--agent", help="One Agent to publish (default: account default)")
    rx.add_argument("--instance", default="desktop", help="Local instance label in the tenant")
    rx.add_argument("--auto-reply", help="Reply to incoming messages with this text (default: state/auto-reply.txt if present)")
    tx = commands.add_parser("send", help="Publish unsigned test text to a relay route or test tenant")
    tx.add_argument("--tenant", required=True)
    tx.add_argument("--message", required=True)
    tx.add_argument("--reply-to", help="Send replies to this existing tenant (default: wait briefly for a reply here)")
    args = parser.parse_args()
    try:
        relay_endpoint(args.url)
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "send":
        return asyncio.run(send(args))
    if bool(args.center) != bool(args.username) or (args.agent and not args.center):
        parser.error("Publishing a binding requires --center and --username")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.instance):
        parser.error("--instance must use ASCII letters, digits, dots, underscores or hyphens")
    asyncio.run(receive(args))
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log(f"Error: {exc}")
        sys.exit(1)
