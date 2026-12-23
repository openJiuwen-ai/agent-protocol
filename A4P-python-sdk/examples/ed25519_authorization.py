"""Run a complete one-request Ed25519 enrollment and authorization flow."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from a4p import (
    A4PClient,
    A4PServer,
    InMemoryCredentialStore,
    sign_user_mandate_with_signer,
)
from a4p.user_signature.ed25519 import (
    Ed25519UserSigner,
    RegisteredEd25519Method,
    ed25519_public_jwk,
)
from a4p.http_server import A4PHTTPServer
from a4p.security import dev_signing_keys_allowed

SERVER_SIGNING_KEY_ENV = "OPERATION_SERVER_ED25519_PRIVATE_KEY"


def install_ephemeral_server_signing_key() -> None:
    """Give the local example server its own throw-away mandate signing key.

    The SDK refuses to fall back to the built-in development key unless
    ``A4P_ALLOW_DEV_KEYS=1`` (or a non-production ``A4P_ENV``) is set, so a
    clean shell would fail the whole flow with an internal error. Generating a
    temporary key keeps the fail-closed default and still lets this example run
    with a single command. An explicitly configured value is left untouched,
    and when the SDK's built-in development key is opted into we leave the
    environment unset so that documented fallback actually takes effect.
    """
    if os.getenv(SERVER_SIGNING_KEY_ENV) is not None or dev_signing_keys_allowed():
        return
    private_key = Ed25519PrivateKey.generate()
    os.environ[SERVER_SIGNING_KEY_ENV] = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    print(
        f"{SERVER_SIGNING_KEY_ENV} is unset; using a temporary server signing key "
        "generated for this example process.",
        file=sys.stderr,
    )


async def main() -> int:
    install_ephemeral_server_signing_key()
    registration_authorization = f"Bearer {secrets.token_urlsafe(32)}"

    async def authenticate_registration(authorization: str) -> str | None:
        if secrets.compare_digest(authorization.encode(), registration_authorization.encode()):
            return "user-1"
        return None

    signature_method = RegisteredEd25519Method(InMemoryCredentialStore())
    http_server = A4PHTTPServer(
        A4PServer(
            server_id="local://ed25519-example",
            user_signature_method=signature_method,
        ),
        host="127.0.0.1",
        port=0,
        authenticate_registration=authenticate_registration,
    )
    exit_code = 0
    try:
        await http_server.start()
        client = A4PClient(
            base_url=f"http://127.0.0.1:{http_server.port}",
            registration_authorization=registration_authorization,
        )

        # The caller owns this private key. The SDK neither persists nor unlocks it.
        private_key = Ed25519PrivateKey.generate()
        registration = await client.register_ed25519_credential(
            {
                "userId": "user-1",
                "publicKey": ed25519_public_jwk(private_key),
                "metadata": {"label": "temporary CLI example key"},
            }
        )
        signer = Ed25519UserSigner(
            credential_id=registration["credential"]["credentialId"],
            private_key=private_key,
        )

        operation = {
            "action": "delete_note",
            "params": {"note_id": "note-1"},
        }
        prepared = await client.prepare_operation_authorization(
            {
                "agentId": "agent-1",
                "userId": "user-1",
                "operation": operation,
                "validitySeconds": 60,
            }
        )
        if prepared.mandate is None:
            raise RuntimeError(prepared.rejectReason or "prepare failed")
        signed_mandate = sign_user_mandate_with_signer(
            prepared.mandate,
            user_signer=signer,
        )
        completed = await client.complete_operation_authorization(
            {
                "signedMandate": signed_mandate,
                "operation": operation,
            }
        )
        print(
            json.dumps(
                {
                    "credentialId": signer.credential_id,
                    "approved": completed.approved,
                    "operationId": completed.operationId,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Ed25519 authorization example failed: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        try:
            await http_server.stop()
        except (OSError, RuntimeError) as exc:
            print(f"Failed to stop the local A4P server: {exc}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
