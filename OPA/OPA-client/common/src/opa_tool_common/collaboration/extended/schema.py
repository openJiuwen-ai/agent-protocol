"""Work tools use the verified AgentAddress and ProfileId returned by Core."""
import base64
from copy import deepcopy
from functools import lru_cache
import hashlib
import json

from jsonschema import Draft202012Validator

from ..contract_adapter import external, validator

TEXT = {"type": "string", "pattern": r"\S"}
AGENT = dict(type="string", pattern=r"^[a-z0-9.-]+/[a-z0-9-]+@[a-z0-9.-]+(?![\s\S])",
             description="复制所选名片的完整 agent_id。续答使用原任务的 to。")
PROFILE = dict(type="string", pattern=r"^[a-z][a-z0-9_-]{0,63}(?![\s\S])",
               description="逐字复制同一张名片的 profile_id，不填姓名、展示名或职责。回答补问可省略。")
TASK = {"type": "string", "pattern": "^tsk_[A-Za-z0-9]+$"}
MISSING = validator("opa_send", "result").schema["$defs"]["MissingItem"]


def obj(required, **props):
    return dict(type="object", properties=props, required=required.split(), additionalProperties=False)


FILE = obj("type name mime size sha256 bytes", type={"const": "file"}, name=TEXT, mime=TEXT,
           size={"type": "integer", "minimum": 0}, sha256={"type": "string", "pattern": "^[a-f0-9]{64}$"},
           bytes={"type": "string", "maxLength": 700000})
PART = {"oneOf": [obj("type text", type={"const": "text"}, text=TEXT), FILE,
                  obj("type data", type={"const": "data"}, schema=TEXT, data={"type": "object"})]}
PARTS = {"oneOf": [TEXT, {"type": "array", "minItems": 1, "maxItems": 64, "items": PART}]}
MUTATIONS = ("write", "delete", "move")
FILE_TEXT = {"type": "string", "maxLength": 65536}
PARAMS = {
    "workspace_read": obj("resource_id", resource_id=TEXT),
    "workspace_tool": obj("tool_id operation args", tool_id=TEXT, operation=TEXT,
                          args={"type": "object", "description": "按获准流程给出的参数填写业务字段"}),
    "opa_find": {**obj("", exact_match=TEXT, intent=TEXT, cursor=TEXT,
                       limit=dict(type="integer", minimum=1, maximum=100)),
                 "anyOf": [{"required": ["exact_match"]}, {"required": ["intent"]}]},
    "opa_task": validator("opa_task", "params").schema,
    "opa_send": {**obj("to parts", to=AGENT, parts=PARTS, profile_id=PROFILE,
                       task=dict(TASK, description="回答 needs_input（任务状态 input_required）时"
                                                   "必填该补问的原任务号。新委托省略。"),
                       allow_forward=dict(type="boolean", description="仅主人新发委托时可传。"
                                                                    "续答时必须省略，不能传 false。")),
                 "anyOf": [{"required": ["profile_id"]}, {"required": ["task"]}]},
    "opa_reply": obj("content", content=PARTS, type={"enum": ["ask", "final"]},
                     missing={"type": "array", "items": MISSING}),
    "opa_notify": obj("type content", type={"enum": ["notice", "ask", "confirm"]}, content=TEXT,
                      outbound=obj("to parts", to=AGENT, profile_id=PROFILE, parts=PARTS)),
    "opa_close": obj("to profile_id", to=AGENT, profile_id=PROFILE),
    "secretary_read": obj("path", path=TEXT),
    "secretary_write": obj("path", action={"enum": list(MUTATIONS)}, path=TEXT, text=FILE_TEXT, destination=TEXT),
    "secretary_external": obj("share action path", share=TEXT, action={"enum": ["read", *MUTATIONS]},
                              path=TEXT, text=FILE_TEXT, destination=TEXT),
    "secretary_command": obj("command path", command={"enum": ["line_count", "word_count", "unique_line_count"]}, path=TEXT),
}


def normalized(parts):
    return [{"type": "text", "text": parts}] if isinstance(parts, str) else parts


def checked_parts(parts):
    validate(PARTS, parts)
    for part in normalized(parts):
        if part["type"] != "file":
            continue
        if any(x in part["name"] for x in ("/", "\\", "\0")) or part["name"] in (".", ".."):
            raise ValueError("unsafe filename")
        if "bytes" in part:
            content = base64.b64decode(part["bytes"], validate=True)
            if len(content) != part["size"] or hashlib.sha256(content).hexdigest() != part["sha256"]:
                raise ValueError("invalid file digest")
    return normalized(parts)


def display(parts):
    """Never put inline base64 into a prompt or browser notification."""
    visible = []
    for p in checked_parts(parts):
        if p["type"] == "text":
            visible.append(external(p["text"]))
        else:
            visible.append(external(json.dumps({k: v for k, v in p.items() if k != "bytes"}, ensure_ascii=False)))
    return "\n".join(visible)


def validate(schema, value):
    if not Draft202012Validator(schema).is_valid(value):
        raise ValueError("invalid collaboration payload")


def check(name, args):
    validate(PARAMS[name], args)
    if name in ("secretary_write", "secretary_external"):
        action = args.get("action", "write")
        if ("text" in args) != (action == "write") or ("destination" in args) != (action == "move"):
            raise ValueError("invalid file operation")
    json.dumps(args, allow_nan=False)
    if name == "opa_reply" and "missing" in args and args.get("type") != "ask":
        raise ValueError("missing fields only for a question")
    if name == "opa_notify" and (args["type"] == "confirm") != ("outbound" in args):
        raise ValueError("confirm requires an outbound payload")
    if name in ("opa_reply", "opa_send"):
        checked_parts(args["content" if name == "opa_reply" else "parts"])
    if "outbound" in args:
        checked_parts(args["outbound"]["parts"])


@lru_cache
def result_schema(name):
    if name == "opa_close":
        return obj("closed", closed={"const": True})
    if name == "opa_reply":
        return obj("receipt task_state", receipt={"enum": ["accepted", "duplicate"]},
                   task_state={"enum": ["completed", "input_required"]})
    output = deepcopy(validator(name, "result").schema)
    # Keep the bundled JSON schemas intact. Only the Work projection changes.
    if name == "opa_find":
        item = output["properties"]["cards"]["items"]
        old = item["properties"]
        output["properties"]["cards"]["items"] = obj(
            "agent_id profile_id name display_name description skills",
            agent_id=AGENT, profile_id=PROFILE, name=old["username"],
            **{field: old[field] for field in ("display_name", "description", "skills")})
    if name in ("opa_send", "opa_task"):
        defs = output["$defs"]
        defs["Part"] = PART
        del defs["AgentName"], defs["ProfileName"]
        if name == "opa_task":
            rows = [defs["TaskToolDetail"], output["oneOf"][1]["properties"]["tasks"]["items"]]
        else:
            rows = [row for row in output["oneOf"] if "to" in row["properties"]]
        for row in rows:
            del row["properties"]["cardName"]
            row["properties"].update(to=AGENT, profile_id=PROFILE)
            row["required"] = ["profile_id" if k == "cardName" else k for k in row["required"]]
    return output


def result(name, args, payload):
    validate(result_schema(name), payload)
    value = deepcopy(payload)
    if name == "opa_task" and ("task" in args) != ("task" in value):
        raise PermissionError("unexpected task result type")
    if name == "opa_reply":
        expected = "input_required" if args.get("type") == "ask" else "completed"
        if value["task_state"] != expected:
            raise PermissionError("unexpected reply state")
    if name in ("opa_send", "opa_task") and value.get("status") != "failed":
        if any(key in args and args[key] != value.get(key) for key in ("to", "profile_id", "task")):
            raise PermissionError("result binding mismatch")
    if "question" in value:
        value["question"] = external(value["question"])
    for msg in [value.get("reply", {})] + [x["message"] for x in value.get("messages", [])]:
        if msg.get("parts"):
            msg["parts"] = [{"type": "text", "text": display(msg["parts"])}]
    return value
