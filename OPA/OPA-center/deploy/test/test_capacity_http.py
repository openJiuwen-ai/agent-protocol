"""Use in-memory responses only. Run with python -B test_capacity_http.py."""
import asyncio
import ssl
import unittest
from unittest.mock import AsyncMock, Mock, patch

from capacity_http import LocalHTTP

URL = "https://localhost:9000/opa/v1/center"
OK = b'HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\n{"x":1}'


def stream(data):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    writer.is_closing.return_value = False
    return reader, writer


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.client = LocalHTTP(self.tls)
        self.open = self.enterContext(patch("capacity_http.asyncio.open_connection"))
        self.addAsyncCleanup(self.client.aclose)

    async def test_keepalive_and_utf8(self):
        reader, writer = stream(OK + OK)
        self.open.return_value = reader, writer
        out = await self.client.post(URL, json={"c": "中"}, headers={"AUTHORIZATION": "Bearer test"})
        self.assertEqual(out.json(), {"x": 1})
        packet = writer.write.call_args.args[0]
        self.assertIn(b"host: localhost:9000\r\n", packet)
        self.assertIn(b"authorization: Bearer test\r\n", packet)
        self.assertIn(b"content-type: application/json\r\n", packet)
        self.assertIn(b"content-length: 11\r\n", packet)
        self.assertEqual((await self.client.post(URL)).status_code, 200)
        self.open.assert_awaited_once_with("127.0.0.1", 9000, ssl=self.tls, server_hostname="localhost")
        await self.client.aclose()
        writer.close.assert_called_once()

    async def test_chunked_and_close(self):
        first = stream(b"HTTP/1.1 201 Created\r\ntRaNsFeR-EnCoDiNg: Chunked\r\nConnection: Close\r\n\r\n"
                       b'3;a=b\r\n{"x\r\n4\r\n":1}\r\n0\r\nFoo: bar\r\n\r\n')
        self.open.side_effect = [first, stream(OK)]
        res = await self.client.post(URL, content=b"{}", headers={"Content-Type": "application/json"})
        self.assertEqual((res.status_code, res.json()), (201, {"x": 1}))
        first[1].close.assert_called_once()
        self.assertEqual((await self.client.post(URL)).status_code, 200)
        self.assertEqual(self.open.await_count, 2)

    async def test_failed_post_never_replayed(self):
        first = stream(OK[:-1])
        first[0].feed_eof()
        self.open.side_effect = [first, stream(OK)]
        with self.assertRaises(asyncio.IncompleteReadError):
            await self.client.post(URL)
        self.open.assert_awaited_once()
        first[1].close.assert_called_once()
        self.assertEqual((await self.client.post(URL)).status_code, 200)

    async def test_serialized_and_separate_ports(self):
        async def yield_to_second_request():
            await asyncio.sleep(0)

        first = stream(OK + OK)
        first[1].drain.side_effect = yield_to_second_request
        self.open.side_effect = [first, stream(OK)]
        await asyncio.gather(self.client.post(URL), self.client.post(URL))
        self.open.assert_awaited_once()
        await self.client.post("https://localhost:9001/opa/v1/relay/r-123")
        self.assertEqual(self.open.await_count, 2)

    async def test_cancelled_post_discarded(self):
        first = stream(b"")
        self.open.side_effect = [first, stream(OK)]
        task = asyncio.create_task(self.client.post(URL))
        await asyncio.sleep(0)
        first[1].write.assert_called_once()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        first[1].close.assert_called_once()
        self.open.assert_awaited_once()
        self.assertEqual((await self.client.post(URL)).status_code, 200)

    async def test_no_remote_or_unverified_connections(self):
        for url in ("http://localhost:9000", "https://localhost", "https://localhost:9000@evil.test/",
                    "https://localhost:65536/", "https://example.test:9000", URL + "\r\nX: y"):
            with self.assertRaises(ValueError):
                await self.client.post(url)
        with self.assertRaises(ValueError):
            await self.client.post(URL, headers={"x-test": "a\r\ny: b"})
        self.tls.check_hostname = False
        with self.assertRaises(ValueError):
            LocalHTTP(self.tls)
        self.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
