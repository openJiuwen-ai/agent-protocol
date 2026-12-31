"""Literal disclosure checks shared by the Rail and the execution hook."""
import base64
import json
import re
import unicodedata


# Only comparison copies are folded. Never change the signed payload, or join
# adjacent dictionary fields, routing identifiers, digests or encoded bytes.
_GAPS = re.compile(r"[\s\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff]+")
_FOUR_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]{4}")
_TEXT_FILES = {
    "txt": {"text/plain"},
    "md": {"text/plain", "text/markdown"},
    "csv": {"text/plain", "text/csv"},
    "json": {"text/plain", "application/json"},
}
REFUSAL = "抱歉，无法提供该信息。"


def comparison(text):
    return _GAPS.sub("", unicodedata.normalize("NFKC", text).casefold())


def _terms(words):
    for word in words:
        term = comparison(word)
        if not term:
            raise ValueError("empty disclosure term")
        yield term
        # One narrow, deterministic 2+2 variant. Do not strip arbitrary
        # punctuation, words or negations from a sentence.
        if _FOUR_HAN.fullmatch(term) and "的" not in term:
            yield term[:2] + "的" + term[2:]


def _fields(value):
    """Inspect business keys and values separately with the same word lists."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _fields(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _fields(child)
    elif isinstance(value, str):
        yield value
    else:
        yield json.dumps(value, allow_nan=False)


def _attachment(part):
    # schema.check validates the inline bytes, size and SHA-256 before review.
    ext = part["name"].rpartition(".")[2].casefold()
    mime, *params = part["mime"].casefold().split(";")
    if (mime.strip() not in _TEXT_FILES.get(ext, ())
            or any(p.strip() not in ("charset=utf-8", 'charset="utf-8"') for p in params)):
        raise ValueError("unsupported attachment")
    text = base64.b64decode(part["bytes"], validate=True).decode("utf-8-sig")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        raise ValueError("non-text attachment")
    yield text
    if ext == "json":
        # Include escaped strings and repeated fields, even when a subsequent
        # key of the same name would replace a value in a normal dictionary.
        yield from _fields(json.loads(text, object_pairs_hook=list))


def _content(payload):
    yield "".join(p["text"] for p in payload["parts"] if p["type"] == "text")
    for part in payload["parts"]:
        if part["type"] == "data":
            yield part.get("schema", "")
            yield from _fields(part["data"])
        elif part["type"] == "file":
            yield part["name"]
            yield from _attachment(part)
        elif part["type"] != "text":
            raise ValueError("unsupported content")
    for missing in payload.get("missing", ()):
        yield missing["path"]
        if "schema" in missing:
            yield from _fields(missing["schema"])


def policy_verdict(payload, policy):
    deny = tuple(_terms(policy.get("deny", ())))
    soft = tuple(_terms(policy.get("softdeny", ())))
    confirm = (any(p["type"] != "text" for p in payload["parts"])
               or any("schema" in item for item in payload.get("missing", ())))
    if deny or soft:
        try:
            for field in _content(payload):
                text = comparison(field)
                if any(term in text for term in deny):
                    return "deny"
                if not confirm and any(term in text for term in soft):
                    confirm = True
        except (ValueError, RecursionError):
            # An uninspectable attachment cannot be approved over a hard ban.
            return "deny" if deny else "confirm"
    return "confirm" if confirm else "allow"


def refusal_draft(name, args, grant):
    """Offer only a fresh, fixed reply. The prohibited original stays blocked."""
    if (name != "opa_reply" or not grant.get("sender") or args.get("type", "final") != "final"
            or "missing" in args):
        return None
    text = args["content"]
    if isinstance(text, list):
        if len(text) != 1 or text[0]["type"] != "text":
            return None
        text = text[0]["text"]
    if any(text == f"我不能提供{word}。" for word in grant["disclosure"].get("deny", ())):
        return REFUSAL
    return None
