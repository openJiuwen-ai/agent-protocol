"""Trusted directory snapshot, independent of model arguments and Core's lossy find view."""
from copy import deepcopy
import re

from opa_tool_common.collaboration.contract_adapter import check
from opa_tool_common.collaboration.extended.schema import normalized


def is_caller(target, sender):
    return (sender is not None and target["to"] == sender["agent"]
            and target.get("profile_id") == sender.get("profile_id"))


class Directory:
    """Keep both names. In particular, never invert a reg_... id or use a display name as a card."""

    def __init__(self, config, records):
        self.domain = config["organization"]
        self.service = config["service_name"]
        self.agents, self.reverse, self.public = {}, {}, {}
        self.cards, self.ids = {}, {}
        self.user_names = {}
        names = set()
        for row in records:
            short, address, username = row["agent"], row["address"], row["username"]
            public = f"{short}/{self.service}@{self.domain}"
            if (not re.fullmatch("[a-z][a-z0-9-]{0,62}", short)
                    or not re.fullmatch(r"[a-z0-9.-]+/[a-z0-9-]+@[a-z0-9.-]+", address)
                    or address.split("@")[1] != self.domain or address.split("/")[0] != username
                    or username in (".", "..")
                    or short in self.agents or address in self.reverse):
                raise ValueError("invalid or ambiguous directory agent")
            self.agents[short] = (address, username)
            self.reverse[address] = short
            self.public[public] = short
            # Optional user.displayName supplied by the authenticated directory.
            # profile.displayName is a role, not evidence of the person's name.
            display = row.get("user_display_name")
            if isinstance(display, str) and display.strip():
                self.user_names[short] = display.strip()
            for card in row["cards"]:
                profile, name = card["profile_id"], card["name"]
                if (not re.fullmatch("[a-z][a-z0-9_-]{0,63}", profile)
                        or name in names or (address, profile) in self.cards):
                    raise ValueError("ambiguous directory card")
                view = {k: deepcopy(card[k]) for k in ("name", "display_name", "description", "skills")}
                view.update(agent=short, username=username)
                check("opa_find", "result", {"cards": [view]})
                names.add(name)
                self.ids[short, name] = profile
                self.cards[address, profile] = view

    def owner_contact(self, target, card=None):
        """Labels for the owner's UI only. Always keep the exact outbound address."""
        contact = {"address": target}
        if card:
            contact["card"] = card
        short = self.public.get(target, target)
        if short not in self.agents:
            return contact
        if short in self.user_names:
            contact["name"] = self.user_names[short]
        roles = [c["display_name"] for c in self.cards.values()
                 if c["agent"] == short and (not card or c["name"] == card)]
        if len(roles) == 1:
            contact["role"] = roles[0]
        return contact

    @staticmethod
    def _get(table, key):
        try:
            return table[key]
        except (KeyError, TypeError) as exc:
            raise PermissionError("unverified directory mapping") from exc

    def address(self, short):
        return self._get(self.agents, short)[0]

    def public_address(self, address):
        short = self._get(self.reverse, address)
        return f"{short}/{self.service}@{self.domain}"

    def card(self, address, profile):
        return deepcopy(self._get(self.cards, (address, profile)))

    def route(self, target):
        """The tool and Core use exactly the same pair. Labels never select a route."""
        pair = target["to"], target.get("profile_id")
        self._get(self.cards, pair)
        return pair

    def policy_target(self, short, name):
        """Resolve an old policy entry against verified mappings only."""
        address = self.agents.get(short)
        profile = self.ids.get((short, name))
        if address and profile:
            return {"to": address[0], "profile_id": profile}

    def matching_scopes(self, rules, payload):
        target = {key: payload[key] for key in ("to", "profile_id")}
        return [r["scope"] for r in rules if self.policy_target(r["to"], r["card"]) == target
                and (not payload.get("allow_forward") or r.get("allow_forward") is True)]

    def incoming(self, msg):
        """Create a private Client projection. Core alone owns and checks the signed original."""
        data = deepcopy(msg)
        data["cardName"] = self.card(data["to"], data.pop("profile_id"))["name"]
        data["to"] = self.public_address(data["to"])
        sender = data["from"]
        address = sender["agent"]
        sender["agent"] = self.public_address(address)
        if data["origin"] == "secretary":
            sender["cardName"] = self.card(address, sender.pop("profile_id"))["name"]
        elif "profile_id" in sender or "cardName" in sender:
            raise PermissionError("unexpected sender card")
        return data

    def arguments(self, name, args, sender=None):
        data = deepcopy(args)
        if name in ("opa_send", "opa_close"):
            self.route(data)
        if name == "opa_notify" and data["type"] == "confirm":
            out = data["outbound"]
            if not is_caller(out, sender):
                self.route(out)
            out["parts"] = normalized(out["parts"])
        return data

    def result(self, name, raw):
        if name == "opa_find":
            rows = raw if isinstance(raw, list) else raw["cards"]
            cards = []
            for row in rows:
                address, profile = row["agent_id"], row["profile_id"]
                card = self.card(address, profile)
                # Only public discovery fields. Core routes and profile names stay private.
                cards.append(dict(agent_id=address, profile_id=profile, name=card["username"],
                                  display_name=card["display_name"], description=card["description"],
                                  skills=card["skills"]))
            value = dict(cards=cards)
            if isinstance(raw, dict) and "next_cursor" in raw:
                value["next_cursor"] = raw["next_cursor"]
            return value
        value = deepcopy(raw)
        if name in ("opa_send", "opa_task") and value.get("status") != "failed":
            for row in value.get("tasks", [value]):
                self.route(row)
        return value

    def owner_projection(self, kind, raw, address):
        if kind not in ("snapshot", "grants", "receptions"):
            return raw
        rows = deepcopy(raw if isinstance(raw, list) else raw["items"])
        for row in rows:
            if row.get("agent", address) != address:
                raise PermissionError("wrong owner")
            row["cardName"] = self.card(address, row.pop("profile_id"))["name"]
            out = row.get("outbound")
            if out:
                if "profile_id" in out:
                    out["cardName"] = self.card(out["to"], out.pop("profile_id"))["name"]
                out["to"] = self.public_address(out["to"])
        return {"items": rows}
