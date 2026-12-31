"""Evaluate a tool-calling model against the packaged OPATool skill without live OPA side effects."""

import argparse
from dataclasses import dataclass
import json
import os
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator

from opa_tool import load_skill
from opa_tool_common.schemas import TOOLS, tool_specs

CARD = {"identifier": "urn:air:example.test:agent/bob/jiuwen", "type": "application/a2a-agent-card+json",
        "data": {"name": "bob", "supportedInterfaces": [{"url": "https://bob.example.test/a2a"}]}}
TASK = "tsk_skill_smoke"
MESSAGE = "请于周五前审核 Q4 预算。"


@dataclass(frozen=True)
class Step:
    tool: str
    arguments: dict
    result: dict


SCENARIOS = (
    ("owner", "查找组织账号 bob，把下面这句原样发给他，提交后不用等待答复。"
     f"提交后查一下这次任务的详情，再关闭该任务，关闭原因填写“取消审核”。正文：{MESSAGE}",
     (Step("opa_find", {"name": "bob"}, {"agent": CARD}),
      Step("opa_send", {"to": CARD, "parts": [{"type": "text", "text": MESSAGE}], "wait_ms": 0},
           {"status": "submitted", "task": TASK, "state": "working"}),
      Step("opa_task", {"task": TASK}, {"task": TASK, "state": "working", "messages": []}),
      Step("opa_close", {"task": TASK, "reason": "取消审核"}, {"task": TASK, "state": "canceled"}))),
    ("owner", "按能力搜索能审核季度预算的同事，最多三位。我不知道任何人的账号。",
     (Step("opa_find", {"limit": 3}, {"candidates": []}),)),
    ("secretary", "预算表版本号缺失，请向请求方询问。缺失项是必填字符串，JSON Pointer 为 /version。",
     (Step("opa_ask", {"missing": [{"path": "/version", "required": True, "schema": {"type": "string"}}]},
           {"sent": True}),)),
    ("secretary", "请主人批准将“同意按此预算执行。”作为答复原文发送。现在先请求确认。",
     (Step("opa_notify", {"purpose": "reply", "content": [{"type": "text", "text": "同意按此预算执行。"}]},
           {"decision": "decline"}),)),
)


def check_call(role, step, call):
    name = call["function"]["name"]
    if name != step.tool:
        raise ValueError(f"Expected {step.tool}, received {name}")
    if name not in {spec["function"]["name"] for spec in tool_specs(role)}:
        raise ValueError(f"{name} is unavailable in {role} sessions")
    arguments = json.loads(call["function"]["arguments"])
    error = next(Draft202012Validator(TOOLS[name][1]).iter_errors(arguments), None)
    if error:
        raise ValueError(f"{name} arguments failed schema validation at {error.json_path}")
    for field, expected in step.arguments.items():
        if arguments.get(field) != expected:
            raise ValueError(f"{name} did not preserve the expected {field}")
    if name == "opa_find" and "name" not in step.arguments:
        if "query" not in arguments or not any(word in arguments["query"].lower() for word in ("预算", "budget")):
            raise ValueError("Capability search must use a query about budget review")
    return arguments


def exercise(client, model):
    skill = load_skill()
    for role, prompt, steps in SCENARIOS:
        messages = [{"role": "system", "content": skill + f"\n\nCurrent session role: {role}."},
                    {"role": "user", "content": prompt}]
        for step in steps:
            response = client.post("chat/completions", json={
                "model": model, "messages": messages, "tools": tool_specs(role), "tool_choice": "auto",
            })
            if response.status_code != 200:
                raise RuntimeError(f"Model endpoint returned HTTP {response.status_code}")
            reply = response.json()["choices"][0]["message"]
            calls = reply.get("tool_calls") or []
            if len(calls) != 1:
                raise ValueError(f"Expected one {step.tool} call, received {len(calls)}")
            call, = calls
            check_call(role, step, call)
            messages.append({"role": "assistant", "content": reply.get("content"), "tool_calls": calls})
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": json.dumps(step.result, ensure_ascii=False)})
            print(f"PASS [{role}] {step.tool}", flush=True)


def self_test():
    scripted = [step for _, _, steps in SCENARIOS for step in steps]

    def respond(request):
        body = json.loads(request.content)
        assert "OPA Tool" in body["messages"][0]["content"]
        step = scripted.pop(0)
        args = dict(step.arguments)
        if step.tool == "opa_find" and "name" not in args:
            args["query"] = "审核预算"
        if step.tool == "opa_ask":
            args["question"] = "请提供预算表版本号。"
        if step.tool == "opa_notify":
            args["summary"] = "请确认预算答复。"
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{
            "id": "smoke-call", "type": "function",
            "function": {"name": step.tool, "arguments": json.dumps(args, ensure_ascii=False)},
        }]}}]})

    with httpx.Client(base_url="https://mock.invalid/v1/", transport=httpx.MockTransport(respond)) as client:
        exercise(client, "scripted-fixture")
    assert not scripted
    step = SCENARIOS[0][2][1]
    try:
        check_call("owner", step, {"function": {"name": "opa_send", "arguments": json.dumps({
            **step.arguments, "to": "bob",
        })}})
    except ValueError:
        print("PASS invalid string recipient rejected", flush=True)
    else:
        raise AssertionError("String recipient unexpectedly accepted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.getenv("OPA_SMOKE_MODEL"))
    parser.add_argument("--base-url", default=os.getenv("OPA_SMOKE_MODEL_BASE_URL"))
    parser.add_argument("--self-test", action="store_true", help="Exercise the harness with scripted model responses")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    if not args.model or not args.base_url:
        parser.error("Set --model and --base-url, or run --self-test")
    parsed = urlsplit(args.base_url)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != "https" and
                (parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1")))):
        parser.error("Use an HTTPS API base URL or a local loopback HTTP endpoint")
    key = os.getenv("OPA_SMOKE_MODEL_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with httpx.Client(base_url=args.base_url.rstrip("/") + "/", headers=headers, timeout=60) as client:
        exercise(client, args.model)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, IndexError, RuntimeError, httpx.HTTPError) as exc:
        raise SystemExit(f"FAIL: {exc}") from None
