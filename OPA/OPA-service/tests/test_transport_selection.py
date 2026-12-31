"""Service transport selection requires an explicit deployment choice."""
from fixtures.network import NetworkFixture


class TransportSelectionTests(NetworkFixture):
    async def test_direct_requires_explicit_binding_without_relay(self):
        from opa_service.core.assembly import build_transport

        config = self.deployment()
        config["peer_binding"] = "collaboration"
        with self.assertRaises(ValueError):
            build_transport(config, peer_factory=lambda center: center)
        del config["relay"]
        with self.assertRaises(ValueError):
            build_transport(config)
        config["center"]["base_url"] = self.endpoint
        center = build_transport(config, peer_factory=lambda client: client)
        self.assertEqual(center.endpoint, self.endpoint)
        self.assertIsNone(center.relay_url)
        with self.assertRaises(ValueError):
            build_transport(dict(config, peer_channel="legacy"), peer_factory=lambda client: client)
