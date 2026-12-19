"""Agent Card URL fetching and description building."""

import http.client
import ipaddress
import json
import logging
import os
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Optional
from urllib.parse import urlparse
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from .models import AgentCard

logger = logging.getLogger(__name__)

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_MAX_AGENT_CARD_BYTES = 2 * 1024 * 1024  # 2 MiB
_MAX_REDIRECTS = 5
_READ_CHUNK_BYTES = 64 * 1024
_ALLOW_PRIVATE_ENV = "A2X_ALLOW_PRIVATE_AGENT_CARD_URL"


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if the IP address is non-global / unsafe for outbound SSRF.

    Uses ``not ip_obj.is_global`` as the catch-all baseline so shared CGNAT /
    cloud metadata ranges such as 100.64.0.0/10 (e.g. 100.100.100.200) are
    also blocked alongside private/loopback/link-local addresses.
    """
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _allow_private_by_env() -> bool:
    return os.environ.get(_ALLOW_PRIVATE_ENV, "").strip().lower() in {"1", "true", "yes"}


def _resolve_host_with_timeout(hostname: str, port: int, timeout: float):
    """Resolve hostname with a bounded wait so stalled DNS cannot block indefinitely."""
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(socket.getaddrinfo, hostname, port, 0, socket.SOCK_STREAM)
    try:
        return future.result(timeout=timeout)
    except FuturesTimeoutError as exc:
        raise ValueError(
            f"DNS resolution timed out for Agent Card URL host {hostname!r}"
        ) from exc
    finally:
        # Do not wait for a blocked getaddrinfo worker thread on timeout.
        pool.shutdown(wait=False, cancel_futures=True)


def _remaining_budget(deadline: float, stage: str) -> float:
    """Return remaining seconds before ``deadline``, or raise TimeoutError."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Agent Card fetch timed out during {stage}")
    return remaining


def _resolve_and_validate_agent_card_url(
    url: str,
    *,
    allow_private_networks: bool = False,
    timeout: float = 10.0,
) -> tuple[str, Optional[str]]:
    """Validate an Agent Card URL and return ``(clean_url, pinned_ip)``.

    When ``allow_private_networks`` is False, resolves DNS once (with ``timeout``)
    and validates every resolved IP against ``_is_disallowed_ip``, returning the
    first validated IP so the caller can pin the TCP connection to it and avoid
    DNS-rebinding TOCTOU.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Agent Card URL must be a non-empty string")

    clean_url = url.strip()
    parsed = urlparse(clean_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(
            f"Unsupported URL scheme {scheme!r} for Agent Card fetch; "
            "only 'http' and 'https' are allowed"
        )

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Agent Card URL must include a valid hostname")

    if allow_private_networks:
        return clean_url, None

    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            raise ValueError(
                f"Agent Card URL host {hostname!r} resolves to a restricted address"
            )
        return clean_url, str(ip_obj)

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_infos = _resolve_host_with_timeout(hostname, port, timeout=timeout)
    except socket.gaierror as exc:
        raise ValueError(f"Failed to resolve Agent Card URL host {hostname!r}: {exc}") from exc

    if not addr_infos:
        raise ValueError(f"No addresses resolved for Agent Card URL host {hostname!r}")

    pinned_ip: Optional[str] = None
    for _, _, _, _, sockaddr in addr_infos:
        resolved_ip = ipaddress.ip_address(sockaddr[0])
        if _is_disallowed_ip(resolved_ip):
            raise ValueError(
                f"Agent Card URL host {hostname!r} resolves to a restricted address"
            )
        if pinned_ip is None:
            pinned_ip = str(resolved_ip)

    return clean_url, pinned_ip


def _validate_agent_card_url(
    url: str,
    *,
    allow_private_networks: bool = False,
    timeout: float = 10.0,
) -> str:
    """Validate an Agent Card URL against scheme and SSRF restrictions."""
    clean_url, _ = _resolve_and_validate_agent_card_url(
        url,
        allow_private_networks=allow_private_networks,
        timeout=timeout,
    )
    return clean_url


def _record_pinned_ip(pinned_ips: dict[tuple[str, int], str], url: str, pinned_ip: Optional[str]) -> None:
    if not pinned_ip:
        return
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return
    port = parsed.port or (443 if (parsed.scheme or "").lower() == "https" else 80)
    pinned_ips[(host, port)] = pinned_ip


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects directly to a pre-validated IP address."""

    def __init__(self, host, port=None, *args, pinned_ips=None, **kwargs):
        super().__init__(host, port, *args, **kwargs)
        self._pinned_ips = pinned_ips if pinned_ips is not None else {}

    def connect(self):
        target_host = self._pinned_ips.get((self.host.lower(), self.port), self.host)
        self.sock = socket.create_connection(
            (target_host, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to a pre-validated IP while keeping SNI/cert host check."""

    def __init__(self, host, port=None, *args, pinned_ips=None, **kwargs):
        super().__init__(host, port, *args, **kwargs)
        self._pinned_ips = pinned_ips if pinned_ips is not None else {}

    def connect(self):
        target_host = self._pinned_ips.get((self.host.lower(), self.port), self.host)
        raw_sock = socket.create_connection(
            (target_host, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class _PinnedHTTPHandler(HTTPHandler):
    """HTTPHandler using ``_PinnedHTTPConnection`` to prevent DNS rebinding."""

    def __init__(self, pinned_ips: dict[tuple[str, int], str]):
        super().__init__()
        self._pinned_ips = pinned_ips

    def http_open(self, req):
        return self.do_open(self._make_connection, req)

    def _make_connection(self, host, **kwargs):
        return _PinnedHTTPConnection(host, pinned_ips=self._pinned_ips, **kwargs)


class _PinnedHTTPSHandler(HTTPSHandler):
    """HTTPSHandler using ``_PinnedHTTPSConnection`` to prevent DNS rebinding."""

    def __init__(self, pinned_ips: dict[tuple[str, int], str], context=None):
        super().__init__(context=context or ssl.create_default_context())
        self._pinned_ips = pinned_ips

    def https_open(self, req):
        return self.do_open(self._make_connection, req, context=self._context)

    def _make_connection(self, host, **kwargs):
        return _PinnedHTTPSConnection(host, pinned_ips=self._pinned_ips, **kwargs)


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Validate and IP-pin every redirect target within the shared deadline."""

    max_redirections = _MAX_REDIRECTS

    def __init__(
        self,
        *,
        allow_private_networks: bool = False,
        timeout: float = 10.0,
        deadline: Optional[float] = None,
        pinned_ips: Optional[dict[tuple[str, int], str]] = None,
    ):
        super().__init__()
        self._allow_private_networks = allow_private_networks
        self._timeout = timeout
        self._deadline = deadline
        self._pinned_ips = pinned_ips if pinned_ips is not None else {}

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hop_timeout = (
            _remaining_budget(self._deadline, "redirect validation")
            if self._deadline is not None
            else self._timeout
        )
        clean_url, pinned_ip = _resolve_and_validate_agent_card_url(
            newurl,
            allow_private_networks=self._allow_private_networks,
            timeout=hop_timeout,
        )
        _record_pinned_ip(self._pinned_ips, clean_url, pinned_ip)
        return super().redirect_request(req, fp, code, msg, headers, clean_url)


def _read_bounded(resp, *, max_bytes: int, deadline: float) -> bytes:
    """Read response body in chunks enforcing both byte cap and total deadline."""
    read_fn = getattr(resp, "read1", resp.read)
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("Timed out reading Agent Card response body")
        remaining = max_bytes - total + 1
        chunk = read_fn(min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(
                f"Agent Card response exceeds maximum allowed size of {max_bytes} bytes"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def fetch_agent_card(
    url: str,
    timeout: int = 10,
    *,
    allow_private_networks: Optional[bool] = None,
    max_bytes: int = _MAX_AGENT_CARD_BYTES,
) -> AgentCard:
    """Fetch an A2A Agent Card from a URL and parse it into an AgentCard model.

    ``timeout`` acts as a unified end-to-end deadline covering DNS resolution,
    redirect validation, socket connection, and bounded response-body reading.
    Disables environment HTTP/HTTPS proxies via ``ProxyHandler({})`` and pins
    outbound HTTP/HTTPS connections to the IP address validated during DNS
    resolution (preserving TLS SNI / certificate hostname verification) to
    prevent DNS-rebinding SSRF.
    """
    allow_private = (
        _allow_private_by_env()
        if allow_private_networks is None
        else allow_private_networks
    )
    total_timeout = max(float(timeout), 0.1)
    deadline = time.monotonic() + total_timeout
    pinned_ips: dict[tuple[str, int], str] = {}

    validated_url, pinned_ip = _resolve_and_validate_agent_card_url(
        url,
        allow_private_networks=allow_private,
        timeout=_remaining_budget(deadline, "DNS resolution"),
    )
    _record_pinned_ip(pinned_ips, validated_url, pinned_ip)

    req = Request(
        validated_url,
        headers={"Accept": "application/json", "User-Agent": "A2XRegistry/1.0"},
    )
    opener = build_opener(
        ProxyHandler({}),
        _PinnedHTTPHandler(pinned_ips),
        _PinnedHTTPSHandler(pinned_ips),
        _SafeRedirectHandler(
            allow_private_networks=allow_private,
            timeout=total_timeout,
            deadline=deadline,
            pinned_ips=pinned_ips,
        ),
    )
    connect_timeout = _remaining_budget(deadline, "HTTP connection")
    with opener.open(req, timeout=connect_timeout) as resp:
        raw = _read_bounded(resp, max_bytes=max_bytes, deadline=deadline)
        # Try UTF-8 first, fall back to declared encoding or latin-1
        charset = resp.headers.get_content_charset() or "utf-8"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode(charset, errors="replace")
        data = json.loads(text)
    return AgentCard(**data)


def build_description(card: AgentCard) -> str:
    """Build a rich description from an AgentCard by aggregating description + skills.

    Example output:
        "Provides weather info. Skills: [get_forecast] Get weather forecast for a city;
         [get_alerts] Get weather alerts"
    """
    parts = [card.description.rstrip(".") + "."] if card.description else []
    if card.skills:
        skill_strs = []
        for s in card.skills:
            label = f"[{s.name}]" if s.name else ""
            desc = s.description or ""
            skill_strs.append(f"{label} {desc}".strip())
        if skill_strs:
            parts.append("Skills: " + "; ".join(skill_strs))
    return " ".join(parts)
