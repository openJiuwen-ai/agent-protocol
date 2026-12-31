"""Adapt Gateway-local paths and encryption to the standalone stores."""

from opa_service.credentials import RegistryCredentials
from opa_service.state_store import OPAStateStore

from agent_gateway.auth.session_store import auth_dir, decrypt_json, derive_local_secret, encrypt_json
from agent_gateway.common.paths import get_profile_data_dir


def registry_credentials():
    return RegistryCredentials(get_profile_data_dir() / "opa" / "credentials.sqlite3",
                               encrypt=encrypt_json, decrypt=decrypt_json)


def state_store(scope=None):
    root = auth_dir()
    if scope:
        from hashlib import sha256
        root = root / "accounts" / sha256(scope.encode("utf8")).hexdigest()
        root.mkdir(parents=True, exist_ok=True)
    return OPAStateStore(root / "opa-state.sqlite3", encrypt=encrypt_json, decrypt=decrypt_json,
                         audit_key=derive_local_secret(b"opa-state-audit-v1:"))
