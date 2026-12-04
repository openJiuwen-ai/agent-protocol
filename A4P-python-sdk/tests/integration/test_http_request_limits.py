from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time

import pytest

from a4p.http_server import (
    DEFAULT_READ_TIMEOUT_SECONDS,
    MAX_HEADER_COUNT,
    MAX_HEADER_LINE_SIZE,
    MAX_HEADER_SIZE,
    MAX_REQUEST_LINE_SIZE,
    A4PHTTPServer,
    a4p_http_read_timeout,
)
from tests.http_support import read_http_response


async def _raw_http_request(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    response = await read_http_response(reader)
    writer.close()
    await writer.wait_closed()
    return response


async def _exchange(request: bytes) -> bytes:
    server = A4PHTTPServer(object(), host="127.0.0.1", port=0)  # type: ignore[arg-type]
    await server.start()
    try:
        return await _raw_http_request(server.port, request)
    finally:
        await server.stop()


async def _raw_http_request_then_eof(port: int, request: bytes) -> bytes:
    """发送请求后立即关闭写端，模拟「声明的 Content-Length 比实际发的多」。"""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()
    response = await read_http_response(reader)
    writer.close()
    await writer.wait_closed()
    return response


async def _exchange_then_eof(request: bytes) -> bytes:
    server = A4PHTTPServer(object(), host="127.0.0.1", port=0)  # type: ignore[arg-type]
    await server.start()
    try:
        return await _raw_http_request_then_eof(server.port, request)
    finally:
        await server.stop()


def test_http_malformed_request_line_returns_400() -> None:
    """请求行不足 3 段应返回 400，而不是 500 并回吐内部异常信息。"""

    async def run() -> None:
        for request in (
            b"GET\r\n\r\n",
            b"POST /missing\r\n\r\n",
            b"\r\n",
        ):
            response = await _exchange(request)
            assert response.startswith(b"HTTP/1.1 400 Bad Request"), request
            assert b"bad_request" in response
            assert b"internal_error" not in response
            assert b"not enough values to unpack" not in response

    asyncio.run(run())


def test_http_rejects_oversized_request_line() -> None:
    """超过 MAX_REQUEST_LINE_SIZE 的请求行应返回 400。"""

    async def run() -> None:
        target = b"/" + b"a" * (MAX_REQUEST_LINE_SIZE + 1)
        response = await _exchange(
            b"POST " + target + b" HTTP/1.1\r\nHost: localhost\r\n\r\n"
        )
        assert response.startswith(b"HTTP/1.1 400 Bad Request"), response[:80]
        assert b"bad_request" in response

    asyncio.run(run())


def test_http_rejects_too_many_headers() -> None:
    """超过 MAX_HEADER_COUNT 的请求头应返回 400，避免无界内存占用。"""

    async def run() -> None:
        header_block = b"".join(
            f"X-Pad-{i}: v\r\n".encode("ascii") for i in range(MAX_HEADER_COUNT + 1)
        )
        response = await _exchange(
            b"POST /missing HTTP/1.1\r\n" + header_block + b"\r\n"
        )
        assert response.startswith(b"HTTP/1.1 400 Bad Request"), response[:80]
        assert b"bad_request" in response

    asyncio.run(run())


def test_http_rejects_oversized_header_block() -> None:
    """单行未超限但总量超过 MAX_HEADER_SIZE 的请求头应返回 400。"""

    async def run() -> None:
        line = b"X-Pad: " + b"a" * (MAX_HEADER_LINE_SIZE - 16) + b"\r\n"
        repeat = MAX_HEADER_SIZE // len(line) + 1
        response = await _exchange(
            b"POST /missing HTTP/1.1\r\n" + line * repeat + b"\r\n"
        )
        assert response.startswith(b"HTTP/1.1 400 Bad Request"), response[:80]
        assert b"bad_request" in response

    asyncio.run(run())


def test_http_normal_request_still_dispatched() -> None:
    """限制放宽不影响正常请求（未知路径仍返回 404）。"""

    async def run() -> None:
        response = await _exchange(
            b"POST /missing HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Length: 2\r\n\r\n{}"
        )
        assert response.startswith(b"HTTP/1.1 404 Not Found"), response[:80]

    asyncio.run(run())


def test_http_rejects_oversized_single_header_line() -> None:
    """单行超过 MAX_HEADER_LINE_SIZE 的请求头应返回 400。

    ``test_http_rejects_oversized_header_block`` 刻意把每行控制在单行上限以内，
    只覆盖总量上限；这里补上「单行上限」这条此前从未被执行的分支。行长度需超过
    ``MAX_HEADER_LINE_SIZE`` 但低于 asyncio 流的默认上限（64 KiB），否则
    ``readline()`` 会先抛 ``ValueError`` 走 "request headers too long" 分支，
    单行上限路径仍然验证不到。
    """

    async def run() -> None:
        line = b"X-Long: " + b"a" * (MAX_HEADER_LINE_SIZE + 64) + b"\r\n"
        assert len(line) > MAX_HEADER_LINE_SIZE
        assert len(line) < 64 * 1024, "需低于 asyncio 流上限，避免走 ValueError 分支"
        response = await _exchange(
            b"POST /missing HTTP/1.1\r\n" + line + b"\r\n"
        )
        assert response.startswith(b"HTTP/1.1 400 Bad Request"), response[:80]
        assert b"bad_request" in response
        assert b"request header line too long" in response

    asyncio.run(run())


def test_http_incomplete_body_returns_400() -> None:
    """Content-Length 声明大于实际发送量时应返回 400，而不是 500。

    ``readexactly`` 在对端提前关闭时会抛 ``asyncio.IncompleteReadError``，它不是
    ``_BadRequest``/``_PayloadTooLarge``，会落到最外层通用分支变成 500，并把异常
    文本回吐给对端 —— 与「畸形输入返回 400 且不泄漏异常文本」的目标相反。
    """

    async def run() -> None:
        request = (
            b"POST /missing HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Length: 100\r\n"
            b"\r\n"
            b"{}"
        )
        response = await _exchange_then_eof(request)
        assert response.startswith(b"HTTP/1.1 400 Bad Request"), response[:120]
        assert b"bad_request" in response
        assert b"incomplete body" in response
        assert b"internal_error" not in response
        assert b"IncompleteReadError" not in response

    asyncio.run(run())


def test_read_http_response_times_out_instead_of_hanging() -> None:
    """对端建立连接后一直不返回数据时，读取必须快速失败而不是挂死。

    服务端「一个连接只处理一个请求」并以 ``Connection: close`` 收尾，所以
    ``reader.read()`` 在正常情况下会立刻拿到响应后遇到 EOF。但若回归导致连接不被
    关闭，无保护的 ``read()`` 会永久阻塞，用例只会挂起直到 CI 全局超时。这里用一条
    真的 TCP 连接（accept 后一个字节都不写）验证超时会转化成失败。
    """

    async def run() -> None:
        loop = asyncio.get_running_loop()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.setblocking(False)
        accepted: list[socket.socket] = []
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", listener.getsockname()[1]
            )
            try:
                # 接受连接但保持静默：服务端「不回响应也不关连接」的回归现场。
                conn, _ = await loop.sock_accept(listener)
                accepted.append(conn)
                started = time.monotonic()
                with pytest.raises(AssertionError, match="never closed the connection"):
                    await read_http_response(reader, timeout=0.2)
                elapsed = time.monotonic() - started
                assert elapsed < 5.0, f"超时未生效，读取耗时 {elapsed:.1f}s"
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            for conn in accepted:
                conn.close()
            listener.close()

    asyncio.run(run())


def test_http_server_drops_client_that_never_finishes_the_request() -> None:
    """建立连接后不发完整请求头的客户端，必须被读超时关闭。

    asyncio 没有内建读超时，``_read_request`` 里的 ``readline()`` 会无限等待：
    一个 slowloris 风格的连接就能长期占住一个任务和一个 fd。``test_read_http_response_times_out_instead_of_hanging``
    只覆盖了客户端侧读取，服务端侧此前完全没有超时。
    """

    async def run() -> None:
        server = A4PHTTPServer(
            object(),  # type: ignore[arg-type]
            host="127.0.0.1",
            port=0,
            read_timeout_seconds=0.2,
        )
        await server.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            try:
                writer.write(b"POST /missing HTTP/1.1\r\nHost: localhost\r\n")
                await writer.drain()
                data = await asyncio.wait_for(reader.read(), timeout=5)
                assert data == b"", f"期望服务端主动关闭连接，实际收到 {data[:60]!r}"
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await server.stop()

    asyncio.run(run())


def test_http_read_timeout_defaults_and_rejects_invalid_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4P_HTTP_READ_TIMEOUT_S 未配置时取默认值，非法值必须显式报错而非静默降级。"""
    monkeypatch.delenv("A4P_HTTP_READ_TIMEOUT_S", raising=False)
    assert a4p_http_read_timeout() == DEFAULT_READ_TIMEOUT_SECONDS

    monkeypatch.setenv("A4P_HTTP_READ_TIMEOUT_S", "not-a-number")
    with pytest.raises(ValueError, match="A4P_HTTP_READ_TIMEOUT_S must be a number"):
        a4p_http_read_timeout()

    monkeypatch.setenv("A4P_HTTP_READ_TIMEOUT_S", "0")
    with pytest.raises(ValueError, match="A4P_HTTP_READ_TIMEOUT_S must be positive"):
        a4p_http_read_timeout()


def test_http_server_rejects_non_positive_read_timeout() -> None:
    """读超时必须为正数，0 或负数会让每个连接被立刻丢弃。"""
    with pytest.raises(ValueError, match="read_timeout_seconds must be positive"):
        A4PHTTPServer(object(), host="127.0.0.1", port=0, read_timeout_seconds=0)


def test_http_read_timeout_rejects_non_finite_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inf / nan / 溢出字面量必须显式报错。

    ``float()`` 接受 ``"inf"``、``"nan"`` 和溢出成 ``inf`` 的 ``"1e400"``：前者让
    读超时永不触发（slowloris 直接失效），后者把每个连接立刻掐断。两者都只能靠
    ``math.isfinite`` 拦下，``> 0`` 比较对 nan 恒为 False，所以旧校验对 nan 报的是
    "must be positive"，语义误导。
    """
    monkeypatch.setenv("A4P_HTTP_READ_TIMEOUT_S", "inf")
    with pytest.raises(ValueError, match="A4P_HTTP_READ_TIMEOUT_S must be finite"):
        a4p_http_read_timeout()

    monkeypatch.setenv("A4P_HTTP_READ_TIMEOUT_S", "nan")
    with pytest.raises(ValueError, match="A4P_HTTP_READ_TIMEOUT_S must be finite"):
        a4p_http_read_timeout()

    monkeypatch.setenv("A4P_HTTP_READ_TIMEOUT_S", "1e400")
    with pytest.raises(ValueError, match="A4P_HTTP_READ_TIMEOUT_S must be finite"):
        a4p_http_read_timeout()

    for non_finite in (float("inf"), float("nan")):
        with pytest.raises(ValueError, match="read_timeout_seconds must be finite"):
            A4PHTTPServer(
                object(),  # type: ignore[arg-type]
                host="127.0.0.1",
                port=0,
                read_timeout_seconds=non_finite,
            )


async def _raw_slow_upload(
    port: int,
    head: bytes,
    chunks: list[bytes],
    delay: float,
) -> bytes:
    """先发请求头，再按固定间隔分块发送 body，最后读取响应。

    服务端可能先按读超时关闭连接，此时继续写会得到 RST —— 那是被测行为本身，
    不能让客户端侧的 ConnectionResetError 掩盖断言。
    """
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(head)
        await writer.drain()
        try:
            for chunk in chunks:
                await asyncio.sleep(delay)
                writer.write(chunk)
                await writer.drain()
        except (ConnectionResetError, ConnectionAbortedError):
            pass
        return await read_http_response(reader)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except BaseException:  # noqa: BLE001
            # 服务端已按读超时关闭连接，收尾阶段的 RST 与断言无关
            pass


def test_http_slow_but_progressing_upload_is_not_cut() -> None:
    """上传慢但持续有进展的客户端不能被读超时掐断。

    读超时的语义是「单次读等不到数据」而不是「整个请求必须在预算内完成」：把
    ``wait_for`` 套在整条 ``readexactly(body_size)`` 上时，1 MiB 的合法上传只要
    低于 100 KiB/s 就会被判超时。这里 4 个 64 KiB 分块、块间隔 0.1s（总耗时
    0.4s）在 0.3s 预算下仍然必须成功，因为每一块都是「立即可读」的。
    """
    chunk_size = 64 * 1024
    body = b'{"pad":"' + b"x" * (chunk_size * 4 - 10) + b'"}'
    chunks = [body[offset:offset + chunk_size] for offset in range(0, len(body), chunk_size)]
    assert len(chunks) == 4 and len(chunks[0]) == chunk_size
    assert len(body) == chunk_size * 4
    body_size = len(body)

    async def run() -> None:
        server = A4PHTTPServer(
            object(),  # type: ignore[arg-type]
            host="127.0.0.1",
            port=0,
            read_timeout_seconds=0.3,
        )
        await server.start()
        try:
            response = await _raw_slow_upload(
                server.port,
                b"POST /missing HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                + f"Content-Length: {body_size}\r\n\r\n".encode("ascii"),
                chunks,
                delay=0.1,
            )
        finally:
            await server.stop()
        assert response.startswith(b"HTTP/1.1 404 Not Found"), response[:120]

    asyncio.run(run())


def test_http_trickling_upload_is_still_cut(caplog: pytest.LogCaptureFixture) -> None:
    """逐字节挤牙膏的上传仍必须被掐断，避免逐读超时退化成无上限。

    每块都要求在一个预算窗口内到齐，所以「每次只发 1 字节」永远凑不满一个
    64 KiB 分块，连接会在预算后关闭（客户端读到 EOF 而不是响应）。

    macOS / Python 3.13 上连接被服务端中止后，``reader.read()`` 会抛出
    ``BrokenPipeError``（而非 ``ConnectionResetError``）；只捕获后两者会让
    "服务端已按预期掐断"的用例反而失败。读侧把 ``ConnectionError`` 这一类
    都当作 EOF，再用日志断言关闭原因确实是读超时，避免把别的异常当成通过。
    """
    caplog.set_level(logging.WARNING, logger="a4p.http_server")

    async def run() -> None:
        server = A4PHTTPServer(
            object(),  # type: ignore[arg-type]
            host="127.0.0.1",
            port=0,
            read_timeout_seconds=0.2,
        )
        await server.start()
        writer = None
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            writer.write(
                b"POST /missing HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Content-Length: 65536\r\n\r\n"
            )
            await writer.drain()
            # 每 50ms 只发 1 字节：0.2s 预算内连一个 64 KiB 分块都凑不满。
            for _ in range(10):
                await asyncio.sleep(0.05)
                try:
                    writer.write(b"x")
                    await writer.drain()
                except OSError:
                    break
            try:
                data = await asyncio.wait_for(reader.read(), timeout=5)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # 服务端按读超时中止连接时，客户端这次读会以 RST/EPIPE 结束 ——
                # 这正是"连接被掐断"的观测形态，等价于读到 EOF。
                data = b""
            assert data == b"", f"期望服务端主动关闭连接，实际收到 {data[:60]!r}"
            # 只认读超时导致的关闭：服务端必须在放弃这个连接时留下 warning。
            assert any(
                "stalled for more than" in record.getMessage()
                for record in caplog.records
            ), [record.getMessage() for record in caplog.records]
        finally:
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()
            await server.stop()

    asyncio.run(run())
