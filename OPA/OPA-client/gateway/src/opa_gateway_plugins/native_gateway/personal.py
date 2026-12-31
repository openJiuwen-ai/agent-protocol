"""Personal Web deployment for OPARuntime. Only Center supplies identities."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from opa_service import Context
from opa_service.core.center import identity
from opa_tool_common.collaboration.bindings import digest

from ..collaboration import contracts as api
from ..collaboration.core_adapter import CoreAdapter
from ..collaboration.core_adapter.directory import Directory
from ..collaboration.store import client_state_dir


class CenterDirectory(Directory):
    """Cache labels only. Service still resolves and verifies the route on every send."""

    def __init__(self, config, address, center):
        self.center = center
        self.local = address
        self.config = config
        super().__init__(config, [])
        self.learn(address)

    def learn(self, address, profile=None, *, row=None):
        username, agent = identity(address, self.domain)
        cards = []
        if profile is not None:
            name = self.center.codec.name(profile)
            cards.append(dict(name=name, profile_id=profile, display_name=row["display_name"] if row else name,
                              description=row["description"] if row else "", skills=row["skills"] if row else []))
        entry = Directory(self.config, [dict(agent=agent, address=address, username=username, cards=cards)])
        if self.agents.get(agent, (address,))[0] != address:
            raise PermissionError("ambiguous Agent")
        if cards and any(k[1] == name and k[0] != agent for k in self.ids):
            raise PermissionError("ambiguous card")
        if profile and not row and (address, profile) in self.cards:
            return
        for key in ("agents", "reverse", "public", "cards", "ids"):
            getattr(self, key).update(getattr(entry, key))

    async def resolve_target(self, target):
        address, profile = target["to"], target["profile_id"]
        if (address, profile) in self.cards:
            return
        # A verified Core lookup can restore a label after reconnect. A display
        # name, policy alias or model-supplied profile is never a directory record.
        row = await self.center.resolve(self.local, address, True, profile)
        if row["agent_id"] != address or row["profile_id"] != profile:
            raise PermissionError("unexpected Center response")
        self.learn(address, profile, row=row)

    def incoming(self, msg):
        # Called exclusively for the signed original handed to CoreHost by Service.
        source = msg["from"]
        self.learn(source["agent"], source.get("profile_id"))
        return super().incoming(msg)

    def result(self, name, raw):
        if name == "opa_find":
            for row in raw["cards"]:
                self.learn(row["agent_id"], row["profile_id"], row=row)
        elif name in ("opa_task", "opa_send") and raw.get("status") != "failed":
            for task in raw.get("tasks", [raw]):
                self.learn(task["to"], task["profile_id"])
        return super().result(name, raw)


def account_policy(settings, address, revision, root):
    """Never select a policy by display name or reuse one after account recreation."""
    path = settings.get("account_file")
    row = None
    if path:
        if not Path(path).is_absolute():
            raise ValueError("expected absolute account file")
        row = json.loads(Path(path).read_text("utf-8-sig")).get(address)
    if row is None or row.get("userRevision") != revision:
        # No granted send scopes, reception profiles or resource shares.
        policy = root / "unconfigured.yaml"
        if not policy.exists():
            with policy.open("x", encoding="utf8") as out:
                out.write("profiles: {}\n")
        if policy.is_symlink() or policy.read_text("utf8") != "profiles: {}\n":
            raise PermissionError("unexpected default policy")
        return policy, {}, {}
    policy = Path(row["policy_file"])
    refs = row["policy_refs"]
    if (not policy.is_absolute() or policy.resolve(strict=True) != policy or not policy.is_file()
            or not isinstance(refs, dict) or not all(isinstance(k, str) and k and isinstance(v, str) and v
                                                     for k, v in refs.items())):
        raise ValueError("invalid personal policy")
    grants = row.get("forward_profiles", {})
    if not isinstance(grants, dict):
        raise ValueError("invalid forwarding profiles")
    return policy, refs, grants


def _reception(policies, principal, card):
    stamp, _ = policies.profile(principal, card)
    return dict(enabled=True, version=stamp.revision, generation=stamp.restriction_epoch)


class PersonalService(CoreAdapter):
    def __init__(self, *, config, session_runtime, notifier, principal, cards, runtime, publication=None):
        transport = runtime.registry_transport
        self.expected = principal
        self.transport = transport
        self.runtime = runtime
        address = transport.center.address(principal.username)
        directory = CenterDirectory(config, address, transport.center)
        policies = session_runtime.hook.policies
        if publication:
            policies.publication = publication
        profiles = self._profiles = {}
        for card in cards:
            key = transport.center.codec.remember(card)
            directory.learn(address, key)
            if card in config["policy_refs"][principal.agent]:
                profiles[key] = _reception(policies, principal, card)

        grants = []
        for target, names in runtime.forward_profiles.items():
            if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
                raise ValueError("invalid forwarding targets")
            for name in names:
                key = transport.center.codec.remember(name)
                directory.learn(target, key)
                grants.append((target, key))

        def build(deployment, *, host):
            # GatewayBridge owns the sole native Service and its existing ledger.
            runtime.bind_gateway(runtime.client, dict(profiles={address: profiles}), work_host=host)
            runtime.bridge.targets = tuple(grants)
            return runtime.bridge.service

        super().__init__(config=config, session_runtime=session_runtime, notifier=notifier, agent=principal.agent,
                         records=[dict(agent=principal.agent, address=address, username=principal.username, cards=[])],
                         login_proof=self.prove, deployment=dict(organization=config["organization"], agents=[address]),
                         builder=build)
        self.directory = directory
        self.owner_contact = directory.owner_contact

    @contextmanager
    def activate_reception(self, candidate, card, version):
        """Install the first local policy without reconnecting or rewriting existing grants."""
        from ..workspace.policy_file import PolicyFileError

        rt, principal = self.runtime, self.expected
        config, policies = rt.service_config, rt.policies
        if (rt.service is not self or not rt.config.get("workspace_setup") or rt.config.get("account_file")
                or self._profiles or self.core.profiles.get(self.address) is not self._profiles
                or config["policy_refs"].get(principal.agent) or policies.publication is not None
                or policies.config is not config or rt.hook.policies is not policies):
            raise PermissionError("reception already configured or detached")
        if self.host.turns or rt.sessions.running or rt.sessions.creating.locked():
            raise PolicyFileError("reception_busy")
        key = self.directory.ids[principal.agent, card]
        candidate.publication = version
        profile = _reception(candidate, principal, card)
        with self._replace_reception(candidate.path, candidate.config["policy_refs"], version, {key: profile}):
            yield

    def reset_workspace(self, version):
        """Unpublish only this principal's Web copy. Keep files and historical records."""
        from contextlib import ExitStack
        from .. import workspace
        from ..workspace.policy_file import PolicyFileError
        from ..workspace.setup import local_copy

        rt, p = self.runtime, self.expected
        setup = rt.config.get("workspace_setup")
        if (not setup or rt.config.get("account_file") or not rt.config.get("web_account_login")
                or rt.service is not self or rt.policies.config is not rt.service_config
                or rt.hook.policies is not rt.policies or self.core.profiles.get(self.address) is not self._profiles):
            raise PermissionError("not a local Web account")
        if self.host.turns or rt.sessions.running or rt.sessions.creating.locked():
            raise PolicyFileError("reset_busy")
        # Roll back the shared policy objects too if the SQLite commit fails.
        with ExitStack() as stack, workspace.database(True) as db:
            plan = workspace.binding(p, db)
            workspace.require(plan and version == plan["version"] and local_copy(setup, p, plan))
            workspace.require(bool(plan.get("policy_ref")) == bool(rt.service_config["policy_refs"].get(p.agent)))
            if plan.get("scope_policy"):
                workspace.require(rt.policies.publication == version)
            path, refs, _ = account_policy(rt.config, self.address, p.user_revision, Path(rt.state.path).parent.resolve())
            db.execute("DELETE FROM publication WHERE id=?", (workspace.identity(p),))
            stack.enter_context(self._replace_reception(path, {p.agent: refs}, None, {}))

    @contextmanager
    def _replace_reception(self, path, refs, version, profiles):
        rt = self.runtime
        config, policies = rt.service_config, rt.policies
        old_profiles, old_version = self._profiles.copy(), policies.publication
        old_refs, old_path = config["policy_refs"], policies.path
        old_file, old_disclosure = rt.config["policy_file"], config["disclosure_policy_ref"]
        try:
            # All readers share the same Policies and config objects. The Core
            # profile map belongs to this adapter and is shared with GatewayBridge.
            config["policy_refs"] = refs
            config["disclosure_policy_ref"] = rt.config["policy_file"] = str(path)
            policies.path = path
            policies.publication = version
            self._profiles.clear()
            self._profiles.update(profiles)
            yield
        except BaseException:
            self._profiles.clear()
            self._profiles.update(old_profiles)
            policies.publication = old_version
            policies.path = old_path
            config["policy_refs"] = old_refs
            config["disclosure_policy_ref"], rt.config["policy_file"] = old_disclosure, old_file
            raise

    async def _connection(self, req, ctx):
        result = await super()._connection(req, ctx)
        bridge = self.runtime.bridge
        binding = self.runtime.client.opa_connection
        if self.active and binding and binding[1] == self.active.source.connection_id:
            bridge.connections[self.address] = binding
        else:
            bridge.connections.pop(self.address, None)
        return result

    def lease_ready(self, active):
        return (self.running and self.active == active and self.transport.ready
                and self.transport.center.is_active(self.address, active.source.connection_id))

    async def disconnect(self, active):
        self.runtime.bridge.connections.pop(self.address, None)
        await self.core.dispatch({"type": "disconnect"},
                                 Context("gateway", self.address, active.source.connection_id))

    def prove(self, result):
        p = self.expected
        binding = self.transport.center.sessions[self.address]
        if (binding.expired or result["owner"] != p.username + "@" + p.org
                or binding.account != p.username or binding.agent != p.agent):
            raise PermissionError("account changed during login")
        # Pending credentials may only heartbeat or close. CenterClient verifies
        # this revision on publication before is_active() can admit the Web owner.
        binding.expected_user_revision = p.user_revision
        return p, datetime.fromtimestamp(binding.session_end, timezone.utc)


def configure_personal(runtime, address):
    settings = runtime.config
    revision = runtime.user_revision
    domain = settings["organization"]
    username, agent = identity(address, domain)
    if not isinstance(revision, str) or not revision.strip():
        raise PermissionError("missing user revision")
    principal = api.Principal(org=domain, username=username, user_revision=revision, agent=agent)
    root = Path(runtime.state.path).parent.resolve()
    local = None
    if settings.get("workspace_setup") and not settings.get("account_file"):
        from ..workspace.setup import bound_policy
        local = bound_policy(settings["workspace_setup"], principal)
    publication = None
    if local:
        policy, refs, publication = local
        runtime.forward_profiles = {}
    else:
        policy, refs, runtime.forward_profiles = account_policy(settings, address, revision, root)
    send = settings["send"]
    config = dict(organization=domain, service_name="jiuwen", registry_url=settings["organization_center_url"],
                  relay_base_url=send["relay_url"], ca_file=settings.get("organization_center_ca_file"),
                  state_directory=str(root), state_protection_ref="gateway-auth", disclosure_policy_ref=str(policy),
                  key_store_ref=None, policy_refs={agent: refs})

    def factory(**kwargs):
        return PersonalService(**kwargs, principal=principal, cards=runtime.cards, runtime=runtime,
                               publication=publication)

    def isolated(binding, workspace, guard):
        key = digest(domain, agent, binding.conversation_id)
        expected = client_state_dir(root) / ("workspace-" + key)
        return (binding.principal == guard.connection.principal == principal
                and config["policy_refs"][agent].get(binding.card_name) == binding.policy_ref == guard.policy.policy_ref
                and workspace == expected == workspace.resolve(strict=True)
                and workspace.is_dir() and (os.name == "nt" or not workspace.stat().st_mode & 0o077)
                and not runtime.policies.path.is_relative_to(workspace))

    settings.update(agent=agent, policy_file=str(policy))
    runtime.factory, runtime.isolation = factory, isolated
    return config
