"""Agent Card URL fetching and description building."""

import ipaddress
import json
import logging
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Optional
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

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


def _validate_agent_card_url(
    url: str,
    *,
    allow_private_networks: bool = False,
    timeout: float = 10.0,
) -> str:
    """Validate an Agent Card URL against scheme and SSRF restrictions."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Agent Card URL must be a non-empty string")

    parsed = urlparse(url.strip())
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
        return url.strip()

    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            raise ValueError(
                f"Agent Card URL host {hostname!r} resolves to a restricted address"
            )
        return url.strip()

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_infos = _resolve_host_with_timeout(hostname, port, timeout=timeout)
    except socket.gaierror as exc:
        raise ValueError(f"Failed to resolve Agent Card URL host {hostname!r}: {exc}") from exc

    if not addr_infos:
        raise ValueError(f"No addresses resolved for Agent Card URL host {hostname!r}")

    for _, _, _, _, sockaddr in addr_infos:
        resolved_ip = ipaddress.ip_address(sockaddr[0])
        if _is_disallowed_ip(resolved_ip):
            raise ValueError(
                f"Agent Card URL host {hostname!r} resolves to a restricted address"
            )

    return url.strip()


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Validate every redirect target before following it."""

    max_redirections = _MAX_REDIRECTS

    def __init__(self, *, allow_private_networks: bool = False, timeout: float = 10.0):
        super().__init__()
        self._allow_private_networks = allow_private_networks
        self._timeout = timeout

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_agent_card_url(
            newurl,
            allow_private_networks=self._allow_private_networks,
            timeout=self._timeout,
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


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

    Disables environment HTTP/HTTPS proxies via ``ProxyHandler({})`` so proxy
    settings cannot bypass the non-global IP validation. Note that ``urllib``
    performs its own socket connect after DNS validation; strict DNS-rebinding
    isolation requires network-layer egress controls in addition to this check.
    """
    allow_private = (
        _allow_private_by_env()
        if allow_private_networks is None
        else allow_private_networks
    )
    deadline = time.monotonic() + max(float(timeout), 0.1)
    validated_url = _validate_agent_card_url(
        url,
        allow_private_networks=allow_private,
        timeout=timeout,
    )
    req = Request(
        validated_url,
        headers={"Accept": "application/json", "User-Agent": "A2XRegistry/1.0"},
    )
    opener = build_opener(
        ProxyHandler({}),
        _SafeRedirectHandler(allow_private_networks=allow_private, timeout=timeout),
    )
    with opener.open(req, timeout=timeout) as resp:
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
