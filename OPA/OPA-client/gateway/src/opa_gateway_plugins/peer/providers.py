"""Registry-backed providers. The node map is administered separately from Agent leases."""
from types import SimpleNamespace
from uuid import uuid4

from opa_service.core.opa import FRAME_PREFIX
from opa_service.core.protocol import epoch


class DirectoryServices:
    """Export only the operations needed by each provider, never the bearer or private key."""

    def __init__(self, center):
        self.center = center

    def for_provider(self, kind):
        center = self.center
        scope = SimpleNamespace(domain=center.domain, gateway_id=center.gateway_id)
        if kind == "identity":
            def current(subject):
                kid, _ = center.signing_identity(subject)
                session = center.sessions[subject]
                return session.agent, session.version, session.route, kid

            scope.current = current
            scope.subject = lambda name: next(a for a, s in center.sessions.items() if s.agent == name)
        elif kind == "presence":
            scope.route = lambda: center.route
            scope.publish = lambda route: setattr(center, "route", route)
        elif kind == "resolver":
            scope.local = frozenset(center.accounts.values())
            scope.identity = center.identity
            scope.agent_row = center.agent_row
        elif kind == "key_resolver":
            scope.public_key = center.public_key
            scope.agent_row = center.agent_row
        elif kind == "signer":
            def sign(actor, data):
                kid, key = center.signing_identity(actor.subject)
                if actor.kid != kid or not data.startswith(FRAME_PREFIX):
                    raise PermissionError("Wrong frame signing scope")
                return key.sign(data)

            scope.sign = sign
        return scope


class Bound:
    def __init__(self, options, scope):
        self.scope = scope

    def attach(self, directory):
        if directory.domain != self.scope.domain or directory.gateway_id != self.scope.node:
            raise ValueError("OPA domain or node does not match peer binding")
        self.directory = directory


class Identity(Bound):
    def __init__(self, sdk, scope):
        super().__init__({}, scope)
        self.sdk = sdk

    def acquire(self, subject):
        center = self.directory
        return self.sdk.PeerParty(subject, center.domain, *center.current(subject))

    def recipient(self, wire):
        subject = self.directory.subject(wire[0])
        actor = self.acquire(subject)
        if actor.wire != wire:
            raise PermissionError("Stale local binding")
        return actor


class Presence(Bound):
    def open(self):
        # One logical ingress for the entire publication, independent of individual sockets.
        if self.directory.route() is not None:
            raise RuntimeError("OPA ingress already published")
        self.route = "r-" + uuid4().hex
        self.directory.publish(self.route)

    def close(self):
        if getattr(self, "route", None) == self.directory.route():
            self.directory.publish(None)


class Resolver(Bound):
    def __init__(self, sdk, options, scope):
        super().__init__(options, scope)
        self.sdk = sdk
        self.nodes = dict(options["map"])
        if not self.nodes or any(node not in scope.nodes for node in self.nodes.values()):
            raise ValueError("Unknown or empty node map")

    def attach(self, center):
        super().attach(center)
        self.by_name = {}
        for agent in self.nodes:
            _, name = center.identity(agent)
            if name in self.by_name or agent in center.local:
                raise ValueError("Ambiguous or local target")
            self.by_name[name] = agent

    async def resolve(self, actor, target, *, inbound):
        if inbound:
            target = self.by_name.get(target)
        if target not in self.nodes:
            raise PermissionError("Unmapped Agent")
        row = await self.directory.agent_row(actor.subject, target)
        party = self.sdk.PeerParty(target, self.scope.domain, row["name"], row["bindingVersion"], row["route"])
        return self.sdk.PeerRoute(party, self.nodes[target], tuple(item["kid"] for item in row["keys"]),
                                  epoch(row["expiresAt"]))


class Keys(Bound):
    async def lookup(self, local, remote, kid):
        key = await self.directory.public_key(remote.party.subject, kid, requester=local.subject)
        row = await self.directory.agent_row(local.subject, remote.party.subject)
        if (row["bindingVersion"] != remote.party.version or row["route"] != remote.party.route
                or not any(item["kid"] == kid for item in row["keys"])):
            raise PermissionError("Remote identity changed during verification")
        return key


class Signer(Bound):
    async def sign(self, actor, data):
        return self.directory.sign(actor, data)


class Verifier:
    def __init__(self, options, scope):
        pass

    async def verify(self, key, data, signature):
        key.verify(signature, data)
