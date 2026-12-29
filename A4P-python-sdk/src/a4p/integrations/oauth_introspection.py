"""OAuth 2.0 / OIDC Token Introspection (RFC 7662) registration authenticator."""

from __future__ import annotations

import asyncio
import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from typing import Any


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so HTTPS cannot downgrade and Basic auth is not forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _parse_bearer(authorization: str) -> str | None:
    if not isinstance(authorization, str):
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _validate_introspection_url(url: str, allow_insecure_http: bool) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "https" and parsed.netloc:
        return
    if (
        parsed.scheme == "http"
        and allow_insecure_http
        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        return
    raise ValueError("introspection_url must use https (http allowed only for loopback)")


def _required_audiences(value: str | Sequence[str] | None) -> frozenset[str]:
    if value is None:
        return frozenset()
    if isinstance(value, str):
        return frozenset({value}) if value else frozenset()
    return frozenset(str(item) for item in value if str(item))


class OAuthIntrospectionAuthenticator:
    """Async ``authenticate_registration`` callback backed by RFC 7662 introspection.

    Returns the configured user-id claim when the access token is active and
    satisfies required scopes/audience; otherwise returns ``None`` (HTTP 401).
    Network/parse failures fail closed without logging the token.
    """

    def __init__(
        self,
        introspection_url: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        user_id_claim: str = "sub",
        required_scopes: Iterable[str] = (),
        required_audience: str | Sequence[str] | None = None,
        timeout_seconds: float = 5.0,
        allow_insecure_http: bool = False,
    ) -> None:
        _validate_introspection_url(introspection_url, allow_insecure_http)
        if client_secret is not None and client_id is None:
            raise ValueError("client_id is required when client_secret is set")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.introspection_url = introspection_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.user_id_claim = user_id_claim
        if isinstance(required_scopes, str):
            scope_values = required_scopes.split()
        else:
            scope_values = [str(scope) for scope in required_scopes]
        self.required_scopes = frozenset(scope for scope in scope_values if scope)
        self.required_audience = _required_audiences(required_audience)
        self.timeout_seconds = float(timeout_seconds)
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    async def __call__(self, authorization: str) -> str | None:
        token = _parse_bearer(authorization)
        if token is None:
            return None
        try:
            payload = await asyncio.to_thread(self._introspect, token)
        except Exception:  # noqa: BLE001 - authentication endpoint must fail closed
            return None
        return self._extract_user_id(payload)

    def _introspect(self, token: str) -> Any:
        form = {"token": token, "token_type_hint": "access_token"}
        if self.client_id is not None and self.client_secret is None:
            form["client_id"] = self.client_id
        data = urllib.parse.urlencode(form).encode("ascii")
        request = urllib.request.Request(
            self.introspection_url,
            data=data,
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        if self.client_id is not None and self.client_secret is not None:
            # RFC 6749 section 2.3.1 requires form-urlencoding before Basic.
            encoded_id = urllib.parse.quote_plus(self.client_id, safe="")
            encoded_secret = urllib.parse.quote_plus(self.client_secret, safe="")
            raw = f"{encoded_id}:{encoded_secret}".encode("utf-8")
            request.add_header("Authorization", "Basic " + base64.b64encode(raw).decode("ascii"))
        with self._opener.open(request, timeout=self.timeout_seconds) as response:
            if getattr(response, "status", 200) < 200 or getattr(response, "status", 200) >= 300:
                return None
            body = response.read()
        return json.loads(body.decode("utf-8"))

    def _extract_user_id(self, payload: Any) -> str | None:
        if not isinstance(payload, dict) or payload.get("active") is not True:
            return None
        if not self._scopes_allowed(payload) or not self._audience_allowed(payload):
            return None
        user_id = payload.get(self.user_id_claim)
        if not isinstance(user_id, str) or not user_id.strip():
            return None
        return user_id.strip()

    def _scopes_allowed(self, payload: dict[str, Any]) -> bool:
        if not self.required_scopes:
            return True
        scope_value = payload.get("scope")
        granted: set[str] = set()
        if isinstance(scope_value, str):
            granted.update(part for part in scope_value.split() if part)
        scp_value = payload.get("scp")
        if isinstance(scp_value, str):
            granted.update(part for part in scp_value.split() if part)
        elif isinstance(scp_value, list):
            granted.update(str(item) for item in scp_value)
        return self.required_scopes <= granted

    def _audience_allowed(self, payload: dict[str, Any]) -> bool:
        if not self.required_audience:
            return True
        aud = payload.get("aud")
        if isinstance(aud, str):
            audiences = {aud}
        elif isinstance(aud, list):
            audiences = {str(item) for item in aud}
        else:
            audiences = set()
        return self.required_audience <= audiences


__all__ = ["OAuthIntrospectionAuthenticator"]
