"""Authenticated Gateway Web adapter for owner confirmations."""

from opa_service.confirmation import Confirmations


def register_web_confirmations(service, channel, config, accounts):
    from pathlib import Path

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    key = load_pem_private_key(Path(config["signing_key"]).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("OPA confirmation signing key must be Ed25519")

    async def publish(account, event, payload):
        for uid, owner in accounts.items():
            if owner == account:
                await channel.send_verified_user_event(uid, event, payload)

    confirmations = Confirmations(
        publish, key, config["key_id"], state_store=service.state_store,
    )
    service.confirmations = confirmations

    async def decide(ws, req_id, params, session_id):
        principal = accounts.get(getattr(ws, "verified_user_id", None))
        try:
            if not principal:
                raise PermissionError("Verified Web login required")
            if not isinstance(params, dict):
                raise ValueError("Invalid confirmation decision")
            await confirmations.decide(
                params.get("request"), principal, params.get("decision"), params.get("note"),
                service.accepts_secretary_updates,
            )
        except (PermissionError, ValueError, OSError, RuntimeError) as exc:
            await channel.send_response(ws, req_id, ok=False, error=str(exc))
            return
        await channel.send_response(ws, req_id, ok=True)

    channel.register_method("opa.confirm.decide", decide, local_only=True)
