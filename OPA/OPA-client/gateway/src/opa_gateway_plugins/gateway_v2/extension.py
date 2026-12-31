"""Gateway 6fe2da369 V2 entry. Keep state scoped to one activation."""
from opa_gateway_plugins.native_gateway.events import SecretaryEvents


def create_extension():
    return SecretaryEvents()
