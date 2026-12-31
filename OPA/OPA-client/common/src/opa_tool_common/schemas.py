"""Function schemas matching the current OPAService text-tool contract."""

OWNER_TOOLS = frozenset({"opa_find", "opa_send", "opa_task", "opa_close"})


def legacy_secretary_plugin(tool):
    return "opa-secretary-" + tool.replace("_", "-")


def object_schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


TEXT = {"type": "string", "minLength": 1}
PARTS = {"type": "array", "minItems": 1, "items": object_schema(
    {"type": {"const": "text"}, "text": TEXT}, ("type", "text"),
)}
CARD = {"type": "object", "required": ["identifier", "data"],
        "properties": {"identifier": TEXT, "data": {"type": "object", "required": ["name"],
                                                     "properties": {"name": TEXT}}}}

TOOLS = {
    "run_skill_command": (
        "Execute one authorized command. Read the installed Skill and references/commands.md with skill_tool. "
        "Do not supply identity, permissions or credentials. If pending, repeat the identical call to get the decision.",
        object_schema({"skill": TEXT, "script": TEXT, "subcommand": TEXT, "args": {"type": "object"}},
                      ("skill", "script", "subcommand", "args"))),
    "opa_find": ("Find an OPA agent by exact account or capability.",
                 {**object_schema({"name": TEXT, "query": TEXT,
                                   "limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
                  "oneOf": [{"required": ["name"]}, {"required": ["query"]}]}),
    "opa_send": ("Send text to the complete Agent Card entry returned by opa_find. "
                 "For a new request, omit task and put all message text in parts.",
                 object_schema({"to": CARD, "parts": PARTS, "task": {
                                    **TEXT, "description": "Exact ID of an existing outgoing task awaiting input. "
                                                            "Omit for a new request; never put a description here.",
                                },
                                "wait_ms": {"type": "integer", "minimum": 0, "maximum": 30000}},
                               ("to", "parts"))),
    "opa_task": ("Read OPA tasks or the history of one task.", object_schema({"task": TEXT})),
    "opa_close": ("Close an OPA task.", object_schema({"task": TEXT, "reason": {"type": "string"}}, ("task",))),
    "opa_ask": ("Ask the requester for missing information.",
                object_schema({"question": TEXT, "missing": {"type": "array", "items": object_schema(
                    {"path": {"type": "string", "pattern": r"^(?:/(?:[^~/]|~[01])*)*$"},
                     "required": {"type": "boolean"}, "schema": {"type": "object"}},
                    ("path", "required", "schema"),
                )}}, ("question",))),
    "opa_notify": ("Ask the owner to approve an action or a reply.",
                   {**object_schema({
                       "purpose": {"type": "string", "enum": ["action", "reply"]}, "summary": TEXT,
                       "action": object_schema({"tool": TEXT, "params": {"type": "object"}},
                                               ("tool", "params")),
                       "content": PARTS,
                   }, ("purpose", "summary")),
                    "oneOf": [
                       object_schema({"purpose": {"const": "action"}, "summary": TEXT,
                                      "action": object_schema({"tool": TEXT, "params": {"type": "object"}},
                                                              ("tool", "params"))},
                                     ("purpose", "summary", "action")),
                       object_schema({"purpose": {"const": "reply"}, "summary": TEXT, "content": PARTS},
                                     ("purpose", "summary", "content")),
                   ]}),
}


def tool_specs(role, *, commands=False):
    if role == "owner":
        names = OWNER_TOOLS
    elif role == "secretary":
        names = {"opa_ask", "opa_notify", "opa_close"}
    else:
        raise ValueError("Unknown OPA tool role")
    if commands:
        names = names | {"run_skill_command"}
    return [{"type": "function", "function": {"name": name, "description": TOOLS[name][0],
                                              "parameters": TOOLS[name][1]}} for name in sorted(names)]
