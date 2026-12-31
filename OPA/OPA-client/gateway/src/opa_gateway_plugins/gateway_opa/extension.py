"""Only this entry point imports the Gateway SDK."""
from agent_gateway.extensions.sdk import peer as sdk
from opa_gateway_plugins.peer.codec import OpaCodec
from opa_gateway_plugins.peer.providers import Identity, Presence, Resolver, Keys, Signer, Verifier


def create_peer_extension():
    return [
        sdk.PeerProvider("protocol", "opa", lambda options, scope: OpaCodec(sdk, scope),
                         requires=frozenset({"bidirectional", "utf8", "mutual-tls", "opa-binding",
                                             "opa-resolver", "ed25519-sign", "ed25519-verify",
                                             "opa-presence", "opa-keys"})),
        sdk.PeerProvider("identity", "opa-session", lambda options, scope: Identity(sdk, scope),
                         provides=frozenset({"opa-binding"})),
        sdk.PeerProvider("presence", "opa-registry", Presence, provides=frozenset({"opa-presence"})),
        sdk.PeerProvider("resolver", "opa-with-node-map", lambda options, scope: Resolver(sdk, options, scope),
                         provides=frozenset({"opa-resolver"})),
        sdk.PeerProvider("key_resolver", "opa-registry", Keys, provides=frozenset({"opa-keys"})),
        sdk.PeerProvider("signer", "ed25519-local", Signer, provides=frozenset({"ed25519-sign"})),
        sdk.PeerProvider("verifier", "ed25519", Verifier, provides=frozenset({"ed25519-verify"})),
    ]
