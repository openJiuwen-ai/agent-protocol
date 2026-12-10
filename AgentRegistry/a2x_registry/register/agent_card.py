"""Agent Card URL fetching and description building."""

import ipaddress
import json
import logging
import os
import socket
from typing import Optional
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import AgentCard

logger = logging.getLogger(__name__)

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_MAX_AGENT_CARD_BYTES = 2 * 1024 * 1024  # 2 MiB
_MAX_REDIRECTS = 5
_ALLOW_PRIVATE_ENV = "A2X_ALLOW_PRIVATE_AGENT_CARD_URL"


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if the IP address is non-global / unsafe for outbound SSRF."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _allow_private_by_env() -> bool:
    return os.environ.get(_ALLOW_PRIVATE_ENV, "").strip().lower() in {"1", "true", "yes"}


def _validate_agent_card_url(
    url: str,
    *,
    allow_private_networks: bool = False,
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
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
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

    def __init__(self, *, allow_private_networks: bool = False):
        super().__init__()
        self._allow_private_networks = allow_private_networks

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_agent_card_url(
            newurl,
            allow_private_networks=self._allow_private_networks,
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_agent_card(
    url: str,
    timeout: int = 10,
    *,
    allow_private_networks: Optional[bool] = None,
    max_bytes: int = _MAX_AGENT_CARD_BYTES,
) -> AgentCard:
    """Fetch an A2A Agent Card from a URL and parse it into an AgentCard model.

    Args:
        url: The HTTP(S) URL to fetch the Agent Card from.
        timeout: HTTP request timeout in seconds.
        allow_private_networks: Allow loopback/private/link-local targets when
            explicitly set to True (or when ``A2X_ALLOW_PRIVATE_AGENT_CARD_URL``
            is enabled). Defaults to False.
        max_bytes: Maximum response body size in bytes.

    Returns:
        Parsed AgentCard.

    Raises:
        ValueError: If the URL fails scheme/host validation or exceeds ``max_bytes``.
        Exception: If the fetch or parse fails.
    """
    allow_private = (
        _allow_private_by_env()
        if allow_private_networks is None
        else allow_private_networks
    )
    validated_url = _validate_agent_card_url(url, allow_private_networks=allow_private)
    req = Request(
        validated_url,
        headers={"Accept": "application/json", "User-Agent": "A2XRegistry/1.0"},
    )
    opener = build_opener(_SafeRedirectHandler(allow_private_networks=allow_private))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(
                f"Agent Card response exceeds maximum allowed size of {max_bytes} bytes"
            )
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
