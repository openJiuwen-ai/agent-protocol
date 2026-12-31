"""Real Core services. Only registry, key provisioning, transport and storage codec are fixtures."""
from datetime import timedelta
import json
import os
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from opa_service import OPAService
from opa_service.core.protocol import SCHEMA

from fixture_service import CARDS, c, now
from opa_gateway_plugins.collaboration.core_adapter import CoreAdapter

A = "hdlinyue/linyue-work@bank.example"
B = "hdsunlan/sunlan-work@bank.example"
RECORDS = [dict(agent="linyue-work", username="hdlinyue", address=A, cards=[]),
           dict(agent="sunlan-work", username="hdsunlan", address=B,
                cards=[dict(card, profile_id=profile) for card, profile in zip(CARDS, ["reg_01", "reg_02"])])]
KEYS = {a: ("v1", Ed25519PrivateKey.generate()) for a in (A, B)}
PEERS = {}


class LocalNetwork:
    ready = True

    def __init__(self, address):
        self.address = address
        self.sent = []

    async def start(self, receive=None, page=None):
        if receive:
            PEERS[self.address] = (receive, page)

    async def stop(self):
        PEERS.pop(self.address, None)

    async def send(self, card, msg):
        self.sent.append(msg)
        return await PEERS[card["agent_id"]][0](msg)

    async def sync(self, card, query):
        return await PEERS[card["agent_id"]][1](query)

    async def login(self, credentials, connection):
        assert credentials == dict(username=self.address.split("/")[0], password="test-only")
        return {"agent_id": self.address}

    async def heartbeat(self, agent, connection):
        assert agent == self.address and connection

    async def public_key(self, agent, kid, **options):
        assert kid == "v1"
        return KEYS[agent][1].public_key()

    async def find(self, sender, arguments, targets):
        rows = [dict(agent_id=B, profile_id=card["profile_id"], name="hdsunlan", route="private")
                for card in RECORDS[1]["cards"] if targets is None or B in targets]
        return {"cards": rows} if "FindToolParams" in SCHEMA["$defs"] else rows

    async def resolve(self, sender, target, refresh, profile_id=None):
        return dict(agent_id=target, profile_id=profile_id)


def make_service(*, config, session_runtime, notifier=None):
    record, = [r for r in RECORDS if config["state_directory"].endswith(r["agent"])]
    address = record["address"]
    net = LocalNetwork(address)

    def build(deployment, *, host):
        profiles = {address: {card["profile_id"]: dict(enabled=True, version="1", generation=0)
                              for card in record["cards"]}}
        return OPAService(center=net, host=host, transport=net, keys={address: KEYS[address]},
                          profiles=profiles, wait_seconds=90 if os.getenv("OPA_TEST_LONG_WAIT") else 27,
                          heartbeat_seconds=20,
                          state_store=SimpleNamespace(path=":memory:", encrypt=json.dumps, decrypt=json.loads))

    def proof(identity):
        assert identity["agent_id"] == address
        principal = c.Principal(org="bank.example", username=record["username"],
                                user_revision="rev1", agent=record["agent"])
        return principal, now() + timedelta(hours=1)

    return CoreAdapter(config=config, session_runtime=session_runtime, notifier=notifier,
                       agent=record["agent"], records=RECORDS, login_proof=proof, builder=build,
                       deployment=dict(organization="bank.example", agents={address: {}}))
