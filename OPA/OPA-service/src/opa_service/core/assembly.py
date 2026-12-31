"""Assemble the service from trusted configuration and host-supplied adapters."""
from pathlib import Path

from ..state_store import OPAStateStore
from .center import CenterClient, gateway_tls
from .registry import PATH
from .relay import RelayTransport
from .runtime import OPAService


def build_transport(config, *, peer_factory=None):
    """Bind the Center client to exactly one transport selected by trusted settings."""
    identity = config.get("gateway_identity", {})
    center, relay = config["center"], config.get("relay")
    direct = "peer_binding" in config
    if (direct != (peer_factory is not None) or direct == bool(relay) or "peer_channel" in config
            or direct and (not config["peer_binding"] or "relay" in config)):
        raise ValueError("Choose either a bound direct peer or a Relay")
    gateway = config["gateway_id"]
    for agent in config["agents"]:
        if agent.split("@")[-1] != config["organization"]:
            raise ValueError("configured Agent belongs to another organization")

    def tls(section):
        return gateway_tls(ca=section.get("server_ca_file"), certificate=identity.get("client_cert_file"),
                           private_key=identity.get("client_key_file"))

    endpoint = center["base_url"].rstrip("/").removesuffix(PATH) + PATH
    directory = CenterClient(endpoint=endpoint, gateway_id=gateway, agents=config["agents"],
                             relay_url=None if direct else relay["url"], tls=tls(center),
                             allow_retired_history=center.get("allow_retired_history") is True)
    if direct:
        return peer_factory(directory)
    return RelayTransport(gateway_id=gateway, relay_url=relay["url"], tls=tls(relay), center=directory)


def build_service(config, *, host, encrypt, decrypt, audit_key, peer_factory=None, **options):
    """Read deployment secrets locally. The host supplies its durable storage codec."""
    transport = build_transport(config, peer_factory=peer_factory)
    directory = transport.center
    root = Path(config["state_directory"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the original database and its WAL together on upgrades.
    path = root / "opa-collaboration.sqlite3"
    previous = root / "opa-v2.sqlite3"
    if previous.exists():
        if path.exists():
            raise ValueError("ambiguous collaboration databases")
        path = previous
    store = OPAStateStore(path, encrypt=encrypt, decrypt=decrypt, audit_key=audit_key)
    options.setdefault("profiles", {a: cfg.get("profiles", {}) for a, cfg in config["agents"].items()})
    for key in ("limits", "retention_seconds"):
        if key in config:
            options.setdefault(key, config[key])
    return OPAService(center=directory, transport=transport, keys=directory.keys, state_store=store,
                      host=host, **options)
