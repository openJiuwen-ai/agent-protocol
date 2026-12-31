"""Trusted, local policy. A grant narrows a policy to one agent and one verified peer."""
from dataclasses import asdict
from pathlib import Path

import yaml
from . import contracts as api
from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.extended.disclosure import comparison
from .extended.resources import validate_resources
from opa_tool_common.collaboration.contract_adapter import text_parts


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def owner_send_scopes(policy, agent):
    rules = policy.get("send", [])
    if not isinstance(rules, list):
        raise ValueError("invalid send policy")
    scopes = []
    for rule in rules:
        if (not isinstance(rule, dict) or set(rule) - {"agent", "to", "card", "scope", "allow_forward"}
                or not all(_text(rule.get(k)) for k in ("agent", "to", "card", "scope"))
                or type(rule.get("allow_forward", False)) is not bool):
            raise ValueError("invalid send scope; migrate literal text rules to reviewed scopes")
        if rule["agent"] == agent:
            scopes.append(rule)
    return scopes


def forwarding(profile):
    rules = profile.get("forward", {})
    if not isinstance(rules, dict) or set(rules) - {"targets", "max_children"}:
        raise ValueError("invalid forwarding policy")
    count, targets = rules.get("max_children", 0), rules.get("targets", [])
    if (type(count) is not int or count < 0 or not isinstance(targets, list)
            or any(not isinstance(t, dict) or set(t) - {"to", "cardName", "scope"}
                   or not all(_text(t.get(k)) for k in ("to", "cardName"))
                   or "scope" in t and not _text(t["scope"]) for t in targets)):
        raise ValueError("invalid forwarding policy")
    scopes = [dict(to=t["to"], card=t["cardName"], scope=t["scope"]) for t in targets if "scope" in t]
    return count, [dict(to=t["to"], cardName=t["cardName"]) for t in targets], scopes


def disclosure(policy):
    rules = policy.get("disclosure", {})
    if (not isinstance(rules, dict) or set(rules) - {"semantic", "deny", "softdeny", "allow_confirm"}
            or any(type(rules.get(key, True)) is not bool for key in ("semantic", "allow_confirm"))
            or any(not isinstance(rules.get(key, []), list)
                   or not all(_text(word) and comparison(word) for word in rules.get(key, []))
                   for key in ("deny", "softdeny"))):
        raise ValueError("invalid disclosure policy")
    return rules


def trusted_turns(profile):
    turns = profile.get("trusted_user_turns", [])
    if not isinstance(turns, list) or any(not isinstance(t, dict) or set(t) != {"text"}
                                          or not _text(t["text"]) for t in turns):
        raise ValueError("invalid trusted intent")
    return turns


def effective_profile(config, profile):
    """A profile cannot remove organization prohibitions or raise a resource ceiling."""
    upper, local = disclosure(config), disclosure(profile)
    combined = {key: list(dict.fromkeys(upper.get(key, []) + local.get(key, [])))
                for key in ("deny", "softdeny")}
    # Accept legacy YAML but never advertise semantic auto-send to a connected Rail.
    combined["semantic"] = False
    combined["allow_confirm"] = upper.get("allow_confirm", True) and local.get("allow_confirm", True)
    if not isinstance(profile.get("resources", {}), dict):
        raise ValueError("invalid profile resources")
    resources = dict(profile.get("resources", {}))
    for group in (config, profile):
        limits = group.get("limits", {})
        if not isinstance(limits, dict) or set(limits) - {"max_changed_lines", "max_bytes"}:
            raise ValueError("invalid profile limits")
        for key, value in limits.items():
            if type(value) is not int or value < 0:
                raise ValueError("invalid profile limit")
            resources[key] = min(value, resources.get(key, value))
    return dict(profile, disclosure=combined, resources=resources,
                trusted_user_turns=trusted_turns(config) + trusted_turns(profile))


def reply_policy(profile, sender, sender_card):
    """Select by the verified caller only. A named agent without a card means owner."""
    turns = trusted_turns(profile)
    rules = profile.get("reply", [])
    if not isinstance(rules, list):
        raise ValueError("invalid reply policy")
    scopes = {"ask": [], "final": []}
    for rule in rules:
        if (not isinstance(rule, dict) or set(rule) - {"to", "card", "scope", "types"}
                or not _text(rule.get("scope")) or ("card" in rule and "to" not in rule)
                or any(not _text(rule[k]) for k in ("to", "card") if k in rule)):
            raise ValueError("invalid reply scope; migrate literal text rules to reviewed scopes")
        types = rule.get("types", ["ask", "final"])
        if not isinstance(types, list) or not types or any(t not in ("ask", "final") for t in types):
            raise ValueError("invalid reply types")
        if "to" in rule and (rule["to"], rule.get("card")) != (sender, sender_card):
            continue
        for kind in types:
            scopes[kind].append(rule["scope"])
    return dict(reply_scopes=scopes, trusted_user_turns=turns)


class Policies:
    def __init__(self, config, path):
        if set(config) != set(api.ServiceConfig.__required_keys__) or not all(
            isinstance(config.get(k), str) and config[k].strip()
            for k in ("state_protection_ref", "disclosure_policy_ref", "organization")
        ):
            raise ValueError("config_invalid")
        self.config = config
        self.path = Path(path)
        self.publication = None
        self.directory = None
        data = self._read()
        disclosure(data)
        owner_send_scopes(data, None)
        for profile in data["profiles"].values():
            if not isinstance(profile, dict):
                raise ValueError("invalid profile")
            if profile.get("enabled") is True:
                self._checked(data, profile)

    def _checked(self, config, profile):
        effective = effective_profile(config, profile)
        forwarding(effective)
        reply_policy(effective, None, None)
        validate_resources(effective["resources"], state=Path(self.config["state_directory"]).resolve(),
                           policy=self.path.resolve())
        return effective

    def _read(self):
        data = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
            raise ValueError("config_invalid")
        return data

    def profile(self, principal, card):
        if principal.org != self.config["organization"]:
            raise PermissionError("wrong organization")
        ref = self.config["policy_refs"].get(principal.agent, {}).get(card)
        config = self._read()
        policy = config["profiles"].get(ref)
        if not ref or not isinstance(policy, dict) or policy.get("enabled") is not True:
            raise PermissionError("inactive profile")
        epoch, revision = policy["restriction_epoch"], policy["revision"]
        if type(epoch) is not int or epoch < 0 or not _text(revision):
            raise ValueError("config_invalid")
        profile = self._checked(config, policy)
        # Personal bindings pin the same effective revision in Core and in
        # SessionRuntime guards, even when different files reuse a YAML revision.
        if self.publication:
            revision = digest(self.publication, ref, revision)
        return api.PolicyStamp(policy_ref=ref, revision=revision, restriction_epoch=epoch), profile

    async def resolve_owner_target(self, rules, target):
        """Restore the verified mapping for a known recipient after a fresh login."""
        resolve = getattr(self.directory, "resolve_target", None)
        if resolve and rules:
            short = target["to"].partition("/")[2].partition("@")[0]
            if any(rule["to"] == short for rule in rules):
                await resolve(target)

    def matching_scopes(self, rules, target):
        if not rules:
            return []
        if self.directory is None:
            raise PermissionError("missing trusted directory")
        return self.directory.matching_scopes(rules, target)

    def authorize(self, ctx, tool, args, *, review=None):
        """Recheck the signed action against live policy. A stale grant is never confirmable."""
        if tool not in ("opa_reply", "opa_send"):
            return
        opts = ctx.options
        if not opts:
            raise PermissionError("missing policy")
        if ctx.turn:
            _, profile = self.profile(ctx.connection.principal, ctx.turn.card_name)
            active = reply_policy(profile, ctx.sender, opts.get("sender_card"))
            evidence = opts.get("reply_context")
            if (ctx.sender != opts["sender"] or not evidence or evidence["turn"] != asdict(ctx.turn)
                    or any(opts.get(k) != v for k, v in active.items())
                    or profile["disclosure"] != opts["disclosure"]):
                raise PermissionError("stale reception policy")
            if review != "confirm" or not profile["disclosure"]["allow_confirm"]:
                raise PermissionError("owner confirmation required")
            if tool == "opa_send":
                scopes = self.matching_scopes(opts.get("send_scopes", []), args)
                if scopes != self.matching_scopes(forwarding(profile)[2], args):
                    raise PermissionError("stale forwarding scope")
            return
        elif tool == "opa_send":
            policy = self._read()
            scopes = self.matching_scopes(opts.get("send_scopes", []), args)
            current = owner_send_scopes(policy, ctx.connection.principal.agent)
            if scopes != self.matching_scopes(current, args) or disclosure(policy) != opts["disclosure"]:
                raise PermissionError("stale owner scope")
            # Preserve configured recipient restrictions and one-hop opt-in.
            restricted = bool(policy.get("send")) or args.get("allow_forward", "task" not in args)
            if review != "allow" or (restricted and not scopes):
                raise PermissionError("owner send or forwarding not authorized")
        else:
            raise PermissionError("role mismatch")
        try:
            text_parts(args["parts"])
        except ValueError as exc:
            raise PermissionError("owner has no attachment approval path") from exc
