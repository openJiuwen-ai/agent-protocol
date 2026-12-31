"""Receive registry credentials for the verified Web owner."""

import asyncio
from base64 import urlsafe_b64decode
import json
from pathlib import Path
import time
import re
import sqlite3


def _decode(segment):
    return urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def register_binding(runtime, service, *, managed_binding, settings):
    key_file = settings["registry_signing_public_key"]
    if managed_binding is None:
        raise ValueError("Registry login requires managed bindings")

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    import httpx
    from .binding import RebindRequired

    key = load_pem_public_key(Path(key_file).read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("OPA_TEST_SIGNING_PUBLIC_KEY must contain an Ed25519 public key")
    issuer = settings["organization_center_url"].rstrip("/")
    credentials = service.registry_credentials
    allowed_accounts = managed_binding.accounts

    async def bind(ws, req_id, params, session_id, user_id=None):
        try:
            token = params["accessToken"]
            header, payload, signature = token.split(".")
            key.verify(_decode(signature), f"{header}.{payload}".encode("ascii"))
            claims = json.loads(_decode(payload))
            account = claims["sub"]
            uid = getattr(ws, "verified_user_id", None)
            if not uid or settings["owner"]["identity_mapping"].get(uid) != account:
                raise ValueError("Verified owner required")
            expected_org = managed_binding.accounts[account]["organization"]
            if (
                json.loads(_decode(header))["alg"] != "EdDSA"
                or account not in allowed_accounts
                or claims["iss"] != issuer
                or claims["org"] != expected_org
                or claims["aud"] != "opa-registry"
                or claims["purpose"] != "binding"
                or not claims["iat"] <= time.time() < claims["exp"]
            ):
                raise ValueError("Invalid binding credentials")
        except (AttributeError, InvalidSignature, KeyError, TypeError, ValueError):
            await runtime.send_response(ws, req_id, ok=False, code="UNAUTHORIZED",
                                        error="Invalid OPA binding credentials")
            return
        identity = issuer, expected_org, account
        try:
            if "leaseToken" in params:
                lease = params["leaseToken"]
                version = params.get("bindingVersion")
                heartbeat = params.get("heartbeatEnabled")
                if (not isinstance(lease, str) or not re.fullmatch(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", lease)
                        or type(version) is not int or version < 1 or type(heartbeat) is not bool):
                    raise ValueError("Invalid registry lease")
                await asyncio.to_thread(
                    credentials.save_lease, identity, token,
                    lease_token=lease, binding_version=version, heartbeat_enabled=heartbeat,
                )
            else:
                await asyncio.to_thread(
                    credentials.save_access, identity, token,
                    expires_at=claims["exp"], issued_at=claims["iat"],
                    member_instance=claims.get("memberInstance") or claims["jti"],
                )
        except (ValueError, KeyError, OSError, sqlite3.Error):
            await runtime.send_response(ws, req_id, ok=False, code="OPA_CREDENTIAL_STORE_FAILED",
                                        error="Could not save OPA registry credentials")
            return
        payload = {"username": account}
        if params.get("publishBinding") is True:
            if managed_binding is None or "leaseToken" in params or type(params.get("replaceBinding", False)) is not bool:
                await runtime.send_response(ws, req_id, ok=False, code="OPA_BINDING_UNAVAILABLE",
                                            error="Managed OPA binding is unavailable")
                return
            try:
                payload["bindingVersion"] = await managed_binding.publish(
                    identity, token, replace=params.get("replaceBinding", False),
                )
            except RebindRequired:
                await runtime.send_response(ws, req_id, ok=False, code="OPA_REBIND_REQUIRED",
                                            error="Explicit OPA rebind is required")
                return
            except (httpx.HTTPError, OSError, KeyError, ValueError, RuntimeError, sqlite3.Error):
                await runtime.send_response(ws, req_id, ok=False, code="OPA_BINDING_FAILED",
                                            error="OPA binding could not be completed")
                return
        await runtime.send_response(ws, req_id, ok=True, payload=payload)

    runtime.register_method("opa.session.bind", bind, local_only=True)
