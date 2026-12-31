"""Validate the owner's selected YAML before previewing or publishing it."""
import re

import yaml

from ..collaboration.policy import effective_profile, forwarding, owner_send_scopes, reply_policy


class PolicyFileError(ValueError):
    """Only fixed reason codes may leave the local Web handler."""


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise PolicyFileError("invalid_yaml")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value) or not all(isinstance(k, str) for k in result):
            raise PolicyFileError("invalid_yaml")
        return result


def _agent(name):
    return isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name)


def permissions(principal, cards, card, text):
    """Validate names without deriving identities from template or file names."""
    if card == "" and text == "":
        return None, []
    if not isinstance(card, str) or not card or card not in cards:
        raise PolicyFileError("invalid_card")
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf8")) > 65536:
        raise PolicyFileError("invalid_file")
    try:
        data = yaml.load(text, Loader=_Loader)
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError) as exc:
        raise PolicyFileError("invalid_yaml") from exc
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
        raise PolicyFileError("invalid_policy")
    if len(data["profiles"]) != 1:
        raise PolicyFileError("single_profile")
    ref, profile = next(iter(data["profiles"].items()))
    if (not ref.strip() or not isinstance(profile, dict) or profile.get("enabled") is not True
            or not isinstance(profile.get("revision"), str) or not profile["revision"].strip()
            or type(profile.get("restriction_epoch")) is not int or profile["restriction_epoch"] < 0):
        raise PolicyFileError("invalid_policy")
    if (set(data) - {"profiles", "send", "disclosure", "limits", "trusted_user_turns"}
            or set(profile) - {"enabled", "revision", "restriction_epoch", "guide", "reply",
                               "resources", "forward", "disclosure", "limits", "trusted_user_turns"}
            or "guide" in profile and not isinstance(profile["guide"], str)):
        raise PolicyFileError("invalid_policy")
    try:
        effective = effective_profile(data, profile)
        count, targets, _ = forwarding(effective)
        reply_policy(effective, None, None)
        sends = owner_send_scopes(data, principal.agent)
    except (ValueError, TypeError) as exc:
        raise PolicyFileError("invalid_policy") from exc
    if profile.get("resources") or count or targets or any(r.get("allow_forward") for r in sends):
        raise PolicyFileError("unsupported_grants")
    visitors = set()
    for rule in profile.get("reply", []):
        address = rule.get("to", "")
        if address.endswith("@example.invalid"):
            raise PolicyFileError("example_address")
        agent = address.partition("/")[0]
        if (not _agent(agent) or agent == principal.agent or "card" in rule
                or address != f"{agent}/jiuwen@{principal.org}"):
            raise PolicyFileError("invalid_visitor")
        visitors.add(address)
    if not visitors:
        raise PolicyFileError("invalid_visitor")
    if len(sends) != len(data.get("send", [])):
        raise PolicyFileError("wrong_owner")
    for rule in sends:
        name = rule["card"]
        if (not _agent(rule["to"]) or rule["to"] == principal.agent or not name.isprintable()
                or name.strip() != name or len(name) > 128):
            raise PolicyFileError("invalid_target")
    summary = dict(profile=ref, send=sends, reply=profile["reply"], disclosure=effective["disclosure"])
    return summary, sorted(visitors)
