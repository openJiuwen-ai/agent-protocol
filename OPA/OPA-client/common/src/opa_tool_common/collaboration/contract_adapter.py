"""Validation of bundled request and result schemas."""
from functools import lru_cache
from html import escape
from importlib.resources import files
import json
import unicodedata

from jsonschema import Draft202012Validator

from . import SCHEMA_TOOLS


def load(name):
    return json.loads(files(__package__).joinpath(name).read_bytes())


ERRORS = frozenset(load("errors.json")["contract_error"])


@lru_cache
def validator(tool, kind):
    if tool not in SCHEMA_TOOLS or kind not in ("params", "result"):
        raise ValueError("unknown OPA schema")
    return Draft202012Validator(load(f"schemas/{tool}.{kind}.schema.json"))


def check(tool, kind, value):
    if not validator(tool, kind).is_valid(value):
        raise ValueError("invalid OPA " + kind)
    names = [value.get("cardName")] + [card.get("name") for card in value.get("cards", [])]
    if any(name and unicodedata.normalize("NFC", name) != name for name in names):
        raise ValueError("noncanonical card name")
    if kind == "params" and tool in ("opa_send", "opa_reply"):
        text_parts(value["parts" if tool == "opa_send" else "content"])


def text_parts(parts):
    if isinstance(parts, str):
        parts = [{"type": "text", "text": parts}]
    if not isinstance(parts, list) or not parts or not all(
        isinstance(p, dict) and set(p) == {"type", "text"} and p["type"] == "text"
        and isinstance(p["text"], str) and p["text"].strip() for p in parts
    ):
        raise ValueError("only nonempty plain text is supported")
    return tuple(p["text"] for p in parts)


def external(text):
    return "<opa-external>" + escape(text, quote=False) + "</opa-external>"
