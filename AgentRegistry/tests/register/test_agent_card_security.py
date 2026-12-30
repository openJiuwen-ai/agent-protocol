"""Security tests for Agent Card URL fetching (scheme, SSRF, redirects, size limits)."""

import io
import json
import socket
import threading
import time
from email.message import Message
from unittest.mock import MagicMock, patch

import pytest

from a2x_registry.register.agent_card import (
    _PinnedHTTPConnection,
    _PinnedHTTPHandler,
    _PinnedHTTPSConnection,
    _PinnedHTTPSHandler,
    _SafeRedirectHandler,
    _read_bounded,
    _resolve_host_with_timeout,
    _validate_agent_card_url,
    fetch_agent_card,
)


def _mock_response(payload: bytes, content_type: str = "application/json; charset=utf-8"):
    headers = Message()
    headers["Content-Type"] = content_type
    resp = MagicMock()
    resp.headers = headers
    stream = io.BytesIO(payload)
    resp.read = stream.read
    resp.read1 = stream.read
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class TestValidateAgentCardUrl:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "file:///etc/passwd",
            "file:///C:/Windows/win.ini",
            "ftp://example.com/card.json",
            "data:application/json,{}",
            "gopher://127.0.0.1:6379/_INFO",
            "http:///no-host",
        ],
    )
    def test_rejects_disallowed_schemes_and_empty_host(self, bad_url):
        with pytest.raises(ValueError):
            _validate_agent_card_url(bad_url)

    @pytest.mark.parametrize(
        "restricted_url",
        [
            "http://127.0.0.1:8080/card.json",
            "http://[::1]/card.json",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/card.json",
            "http://172.16.0.5/card.json",
            "http://192.168.1.10/card.json",
            "http://0.0.0.0/card.json",
            "http://[::ffff:127.0.0.1]/card.json",
            "http://100.100.100.200/latest/meta-data/",
            "http://100.64.0.1/card.json",
        ],
    )
    def test_rejects_private_loopback_and_metadata_ips(self, restricted_url):
        with pytest.raises(ValueError, match="restricted address"):
            _validate_agent_card_url(restricted_url)

    def test_rejects_hostname_resolving_to_private_ip(self):
        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]
        with patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr):
            with pytest.raises(ValueError, match="restricted address"):
                _validate_agent_card_url("https://internal.example.test/card.json")

    def test_allows_public_ip_and_public_dns(self):
        assert _validate_agent_card_url("https://93.184.216.34/card.json") == (
            "https://93.184.216.34/card.json"
        )
        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr):
            assert _validate_agent_card_url("https://agent.example.com/card.json") == (
                "https://agent.example.com/card.json"
            )

    def test_allow_private_networks_opt_in_still_blocks_non_http_schemes(self):
        assert (
            _validate_agent_card_url(
                "http://127.0.0.1:9000/card.json",
                allow_private_networks=True,
            )
            == "http://127.0.0.1:9000/card.json"
        )
        with pytest.raises(ValueError, match="Unsupported URL scheme"):
            _validate_agent_card_url("file:///etc/passwd", allow_private_networks=True)


class TestFetchAgentCardHardening:
    def test_blocks_file_scheme_before_network_or_fs_access(self, tmp_path):
        local_card = tmp_path / "secret.json"
        local_card.write_text(json.dumps({"name": "secret", "description": "leaked"}), encoding="utf-8")
        with pytest.raises(ValueError, match="Unsupported URL scheme"):
            fetch_agent_card(local_card.as_uri())

    def test_redirect_handler_blocks_redirect_to_restricted_target(self):
        handler = _SafeRedirectHandler(allow_private_networks=False)
        req = MagicMock()
        with pytest.raises(ValueError, match="restricted address"):
            handler.redirect_request(
                req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/"
            )
        with pytest.raises(ValueError, match="Unsupported URL scheme"):
            handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

    def test_enforces_max_response_bytes(self):
        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        oversized = b"{" + b"a" * 256 + b"}"
        mock_opener = MagicMock()
        mock_opener.open.return_value = _mock_response(oversized)
        with (
            patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr),
            patch("a2x_registry.register.agent_card.build_opener", return_value=mock_opener),
        ):
            with pytest.raises(ValueError, match="maximum allowed size"):
                fetch_agent_card("https://agent.example.com/card.json", max_bytes=64)

    def test_fetches_valid_public_agent_card(self):
        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        payload = json.dumps(
            {
                "name": "WeatherAgent",
                "description": "Provides weather forecasts",
                "url": "https://agent.example.com",
                "version": "1.0.0",
            }
        ).encode("utf-8")
        mock_opener = MagicMock()
        mock_opener.open.return_value = _mock_response(payload)
        with (
            patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr),
            patch("a2x_registry.register.agent_card.build_opener", return_value=mock_opener),
        ):
            card = fetch_agent_card("https://agent.example.com/.well-known/agent.json")
        assert card.name == "WeatherAgent"
        assert card.description == "Provides weather forecasts"

    def test_fetch_disables_env_proxy_handler(self):
        from urllib.request import ProxyHandler

        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        payload = json.dumps({"name": "ProxyCheck", "description": "ok"}).encode("utf-8")
        mock_opener = MagicMock()
        mock_opener.open.return_value = _mock_response(payload)
        with (
            patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr),
            patch(
                "a2x_registry.register.agent_card.build_opener",
                return_value=mock_opener,
            ) as mock_build,
        ):
            fetch_agent_card("https://agent.example.com/.well-known/agent.json")
        handlers = mock_build.call_args.args
        assert any(isinstance(h, ProxyHandler) and h.proxies == {} for h in handlers)

    def test_dns_resolution_timeout_returns_promptly_without_joining_stalled_worker(self):
        release_dns = threading.Event()

        def stalled_getaddrinfo(*_args, **_kwargs):
            release_dns.wait(timeout=5.0)
            return []

        start = time.monotonic()
        try:
            with patch(
                "a2x_registry.register.agent_card.socket.getaddrinfo",
                side_effect=stalled_getaddrinfo,
            ):
                with pytest.raises(ValueError, match="DNS resolution timed out"):
                    _resolve_host_with_timeout("stalled.example.test", 443, timeout=0.1)
            elapsed = time.monotonic() - start
            assert elapsed < 1.0, f"DNS timeout blocked caller for {elapsed:.2f}s"
        finally:
            release_dns.set()

    def test_read_bounded_uses_read1_and_aborts_trickle_response_at_deadline(self):
        class _TrickleResponse:
            def __init__(self):
                self.read_calls = 0
                self.read1_calls = 0

            def read(self, _size: int = -1) -> bytes:
                self.read_calls += 1
                raise AssertionError("_read_bounded must prefer read1() over read()")

            def read1(self, _size: int = -1) -> bytes:
                self.read1_calls += 1
                time.sleep(0.05)
                return b"x"

        resp = _TrickleResponse()
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="Timed out reading Agent Card response body"):
            _read_bounded(resp, max_bytes=1024, deadline=start + 0.12)
        elapsed = time.monotonic() - start
        assert resp.read_calls == 0
        assert resp.read1_calls >= 2
        assert elapsed < 1.0, f"Trickle response blocked reader for {elapsed:.2f}s"

    def test_pinned_http_and_https_connections_connect_to_validated_ip_and_keep_sni(self):
        pinned = {
            ("agent.example.com", 80): ["93.184.216.34"],
            ("agent.example.com", 443): ["93.184.216.34"],
        }
        fake_sock = MagicMock()

        with patch("a2x_registry.register.agent_card.socket.create_connection", return_value=fake_sock) as mock_conn:
            http_conn = _PinnedHTTPConnection("agent.example.com", 80, timeout=5, pinned_ips=pinned)
            http_conn.connect()
        mock_conn.assert_called_once_with(("93.184.216.34", 80), 5, None)

        fake_ctx = MagicMock()
        fake_ctx.wrap_socket.return_value = MagicMock()
        with patch("a2x_registry.register.agent_card.socket.create_connection", return_value=fake_sock) as mock_conn2:
            https_conn = _PinnedHTTPSConnection(
                "agent.example.com",
                443,
                timeout=5,
                context=fake_ctx,
                pinned_ips=pinned,
            )
            https_conn.connect()
        mock_conn2.assert_called_once_with(("93.184.216.34", 443), 5, None)
        fake_ctx.wrap_socket.assert_called_once_with(fake_sock, server_hostname="agent.example.com")

    def test_pinned_connection_falls_back_across_dual_stack_validated_ips(self):
        pinned = {
            ("dual.example.com", 443): ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"],
        }
        fake_sock = MagicMock()
        fake_ctx = MagicMock()
        fake_ctx.wrap_socket.return_value = MagicMock()

        def _connect_side_effect(addr, _timeout, _src):
            if addr[0].startswith("2606:"):
                raise OSError("IPv6 unreachable")
            return fake_sock

        with patch(
            "a2x_registry.register.agent_card.socket.create_connection",
            side_effect=_connect_side_effect,
        ) as mock_conn:
            https_conn = _PinnedHTTPSConnection(
                "dual.example.com",
                443,
                timeout=5,
                context=fake_ctx,
                pinned_ips=pinned,
            )
            https_conn.connect()

        assert mock_conn.call_count == 2
        assert mock_conn.call_args_list[0].args[0] == ("2606:2800:220:1:248:1893:25c8:1946", 443)
        assert mock_conn.call_args_list[1].args[0] == ("93.184.216.34", 443)
        fake_ctx.wrap_socket.assert_called_once_with(fake_sock, server_hostname="dual.example.com")

    def test_dns_pool_rejects_fast_when_saturated(self):
        with patch("a2x_registry.register.agent_card._DNS_SEMAPHORE") as mock_sem:
            mock_sem.acquire.return_value = False
            with pytest.raises(ValueError, match="DNS resolution pool saturated"):
                _resolve_host_with_timeout("busy.example.test", 443, timeout=1.0)
            mock_sem.acquire.assert_called_once_with(blocking=False)

    def test_redirect_handler_pins_validated_ip_and_enforces_shared_deadline(self):
        pinned: dict[tuple[str, int], list[str]] = {}
        fake_addr = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        handler = _SafeRedirectHandler(
            allow_private_networks=False,
            timeout=5.0,
            deadline=time.monotonic() + 5.0,
            pinned_ips=pinned,
        )
        req = MagicMock()
        req.full_url = "https://origin.example.com/card.json"
        req.get_method.return_value = "GET"
        req.headers = {}
        req.unredirected_hdrs = {}
        with patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr):
            handler.redirect_request(
                req,
                None,
                302,
                "Found",
                {},
                "https://redir.example.com/card.json",
            )
        assert pinned[("redir.example.com", 443)] == [
            "2606:2800:220:1:248:1893:25c8:1946",
            "93.184.216.34",
        ]

        expired_handler = _SafeRedirectHandler(
            allow_private_networks=False,
            timeout=5.0,
            deadline=time.monotonic() - 0.01,
            pinned_ips=pinned,
        )
        with pytest.raises(TimeoutError, match="redirect validation"):
            expired_handler.redirect_request(
                req,
                None,
                302,
                "Found",
                {},
                "https://redir.example.com/card.json",
            )

    def test_redirect_302_closes_fp_without_unbounded_body_read(self):
        pinned: dict[tuple[str, int], list[str]] = {}
        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        handler = _SafeRedirectHandler(
            allow_private_networks=False,
            timeout=5.0,
            deadline=time.monotonic() + 5.0,
            pinned_ips=pinned,
        )
        handler.parent = MagicMock()
        final_resp = MagicMock()
        handler.parent.open.return_value = final_resp

        req = MagicMock()
        req.full_url = "https://origin.example.com/card.json"
        req.get_method.return_value = "GET"
        req.headers = {}
        req.unredirected_hdrs = {}
        req.redirect_dict = {}

        fp = MagicMock()
        fp.read.side_effect = AssertionError("3xx redirect body must not be read unboundedly")
        headers = Message()
        headers["Location"] = "https://redir.example.com/card.json"

        with patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr):
            result = handler.http_error_302(req, fp, 302, "Found", headers)

        assert result is final_resp
        fp.read.assert_not_called()
        fp.close.assert_called_once()
        open_kwargs = handler.parent.open.call_args.kwargs
        assert 0 < open_kwargs["timeout"] <= 5.0

    def test_fetch_installs_pinned_handlers_and_records_validated_ip(self):
        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        payload = json.dumps({"name": "PinnedCheck", "description": "ok"}).encode("utf-8")
        mock_opener = MagicMock()
        mock_opener.open.return_value = _mock_response(payload)
        with (
            patch("a2x_registry.register.agent_card.socket.getaddrinfo", return_value=fake_addr),
            patch("a2x_registry.register.agent_card.build_opener", return_value=mock_opener) as mock_build,
        ):
            fetch_agent_card("https://agent.example.com/.well-known/agent.json")
        handlers = mock_build.call_args.args
        assert any(isinstance(h, _PinnedHTTPHandler) for h in handlers)
        assert any(isinstance(h, _PinnedHTTPSHandler) for h in handlers)
