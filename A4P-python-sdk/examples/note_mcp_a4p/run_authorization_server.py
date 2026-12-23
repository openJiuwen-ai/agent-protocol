"""Run the standalone A4P authorization server for the note demo."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
from pathlib import Path

from a4p import A4PServer, JsonFileCredentialStore
from a4p.user_signature.webauthn import WebAuthnSignatureMethod
from a4p.http_server import A4PHTTPServer
from a4p.security import dev_signing_keys_allowed

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

SERVER_SIGNING_KEY_ENVS = (
    "INTENT_SERVER_ED25519_PRIVATE_KEY",
    "OPERATION_SERVER_ED25519_PRIVATE_KEY",
)


def install_ephemeral_server_signing_keys() -> None:
    """Give the local demo server throw-away mandate signing keys.

    The SDK refuses to fall back to the built-in development key unless
    ``A4P_ALLOW_DEV_KEYS=1`` (or a non-production ``A4P_ENV``) is set, so a
    clean shell would fail while writing the trust configuration. Generating
    temporary keys keeps the fail-closed default and still lets the demo start
    with a single command. Explicitly configured values are left untouched,
    and when the SDK's built-in development key is opted into we leave the
    environment unset so that documented fallback actually takes effect.
    """
    if dev_signing_keys_allowed():
        return
    for env_name in SERVER_SIGNING_KEY_ENVS:
        if os.getenv(env_name) is not None:
            continue
        private_key = Ed25519PrivateKey.generate()
        os.environ[env_name] = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        print(
            f"{env_name} is unset; using a temporary server signing key generated "
            "for this demo process.",
            file=sys.stderr,
        )


async def main() -> None:
    install_ephemeral_server_signing_keys()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="A4P server host.")
    parser.add_argument("--port", type=int, default=8961, help="A4P server port.")
    parser.add_argument(
        "--trusted-keys-output",
        default=".a4p/trusted_server_keys.json",
        help="Write the demo Server's public trust configuration to this JSON file.",
    )
    args = parser.parse_args()
    registration_token = os.getenv("A4P_DEMO_REGISTRATION_TOKEN")
    if not registration_token:
        print(
            "[A4P Server] WARNING: A4P_DEMO_REGISTRATION_TOKEN is unset or empty. "
            "Credential registration is disabled. Set it before starting the server "
            "to register a browser credential.",
            file=sys.stderr,
        )

    async def authenticate_registration(authorization: str) -> str | None:
        if registration_token and secrets.compare_digest(
            authorization.encode(), f"Bearer {registration_token}".encode()
        ):
            return "demo-user"
        return None

    credential_store = JsonFileCredentialStore(".a4p/webauthn_credentials.json")
    signature_method = WebAuthnSignatureMethod(
        credential_store,
        rp_id="localhost",
        rp_name="A4P Note Demo",
        expected_origin="http://localhost:8970",
    )
    a4p_server = A4PServer(
        server_id="local://note-a4p-demo",
        user_signature_method=signature_method,
    )
    trusted_keys_path = Path(args.trusted_keys_output)
    trusted_keys_path.parent.mkdir(parents=True, exist_ok=True)
    trusted_keys_path.write_text(
        json.dumps(a4p_server.server_trust_config(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    a4p_http = A4PHTTPServer(
        a4p_server,
        host=args.host,
        port=args.port,
        authenticate_registration=authenticate_registration,
    )
    await a4p_http.start()

    print(f"[A4P Server] HTTP server: http://{a4p_http.host}:{a4p_http.port}")
    print(f"[A4P Server] Local trust configuration: {trusted_keys_path}")
    print("[A4P Server] User Authorizer is external; use prepare/complete authorization flow.")
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await a4p_http.stop()


if __name__ == "__main__":
    asyncio.run(main())
