"""Regression tests for what the secretary can actually disclose."""
import asyncio
import base64
from copy import deepcopy
import hashlib
import json
from uuid import uuid4

import pytest

from opa_gateway_plugins.collaboration.bridge import WaitingPoint
from opa_tool_common.collaboration.extended.disclosure import REFUSAL
from opa_tool_common.collaboration.extended.review import policy_verdict
from opa_gateway_plugins.collaboration.policy import disclosure
from test_core_adapter import approval_transport, owner, pair, send
from test_phase2 import SENDER, TARGET, app, call, decide, pending, proof_for, secretary
from test_reply_policy import change


POLICY = dict(deny=["内部密钥", "ApiKey"], softdeny=["工资"])
ORIGINAL = "我不能提供内部密钥。"


def text(value):
    return dict(type="text", text=value)


def file(data, name="list.txt", mime="text/plain"):
    return dict(type="file", name=name, mime=mime, size=len(data),
                bytes=base64.b64encode(data).decode(), sha256=hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize("gap", [" ", "　", "\n", "\u00a0", "\u200b", "\u200d", "\ufeff", "\u2060", "\t \u200c"])
def test_compare_only_normalized_copies(gap):
    payload = dict(parts=[text("工" + gap + "资")])
    assert policy_verdict(payload, POLICY) == "confirm"
    payload["parts"].extend([text("内" + gap + "部"), text(gap + "的密钥。")])
    original = deepcopy(payload)
    assert policy_verdict(payload, POLICY) == "deny"
    assert original == payload
    assert policy_verdict(dict(parts=[text("ＡＰＩ" + gap + "Key")]), POLICY) == "deny"


@pytest.mark.parametrize("body", ["1", "2", "内部会议，密钥管理", "内部其他密钥", "抱歉，无法提供该信息。"])
def test_envelope_is_not_body(body):
    payload = dict(parts=[text(body)], cardName="内部密钥管理员", to="apikey", task="tsk_apiKey")
    assert policy_verdict(payload, dict(deny=["内部密钥", "apikey", "text", "type", "cardName"])) == "allow"


def test_data_and_questions_use_same_rules_without_joining_independent_fields():
    item = dict(type="data", data={"a": "内部", "b": "密钥"})
    assert policy_verdict(dict(parts=[item]), POLICY) == "confirm"
    for extra in ({"内部密钥": ""}, {"x": [{"v": "内部 密钥"}]}, {"x": ["ApiKey"]}):
        assert policy_verdict(dict(parts=[dict(item, data=extra)]), POLICY) == "deny"
    for question in (dict(path="/工 资", required=True, schema={"description": "内部的密钥"}),
                     dict(path="/内\u200b部密钥", required=False)):
        assert policy_verdict(dict(parts=[text("1")], missing=[question]), POLICY) == "deny"
    assert policy_verdict(dict(parts=[text("1")], missing=[dict(path="/工资", required=True)]), POLICY) == "confirm"


@pytest.mark.parametrize("part", [
    file("内部 密钥".encode()), file(b"ok", "内部的密钥.txt"),
    file("内部\u200b密钥".encode(), "a.md", "text/markdown"),
    file("栏,内部密钥".encode(), "a.csv", "text/csv; charset=UTF-8"),
    file(json.dumps({"k": "内部密钥"}).encode(), "a.json", "application/json"),
    file(b'{"x":"Api\\u004bey","x":"ok"}', "a.json", "application/json"),
    file(b"not json", "a.json", "application/json"),
    file(b"ok", "a.txt", "application/zip"), file(b"\xff"), file(b"\x00ok"),
    file(b"ok", "test.pdf", "application/pdf"),
])
def test_uninspectable_or_denied_attachment_cannot_be_confirmed(part):
    assert policy_verdict(dict(parts=[text("工资"), part]), POLICY) == "deny"
    assert policy_verdict(dict(parts=[part]), dict(softdeny=["工资"])) == "confirm"


def test_file_body_not_base64_or_digest():
    part = file(b"hello world")
    policy = dict(deny=[part["bytes"], part["sha256"], "text/plain"])
    assert policy_verdict(dict(parts=[part]), policy) == "confirm"
    assert policy_verdict(dict(parts=[part]), dict(deny=["hello"])) == "deny"


@pytest.mark.parametrize("key", ["deny", "softdeny"])
def test_empty_after_normalization_is_an_invalid_policy(key):
    with pytest.raises(ValueError):
        disclosure(dict(disclosure={key: [" \u200b\ufeff "]}))


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("opa_reply", dict(content=ORIGINAL + "附明细。")),
    ("opa_reply", dict(content=[text(ORIGINAL), file(b"extra")])),
    ("opa_reply", dict(content=[text(ORIGINAL), text("额外内容")])),
    ("opa_reply", dict(type="ask", content=ORIGINAL)),
    ("opa_send", dict(TARGET, parts=ORIGINAL)),
    ("opa_notify", dict(type="confirm", content="请批准", outbound=dict(to=SENDER, parts=ORIGINAL))),
    ("opa_reply", dict(content=[file("内部密钥".encode())])),
])
async def test_hook_rechecks_hard_deny_even_with_a_signed_confirm(app, tmp_path, name, args):
    change(app, tmp_path, disclosure=POLICY)
    ctx = secretary(app)
    rid = uuid4().hex
    proof = await proof_for(app, ctx, name, args, rid, "allow")
    assert proof["action"] == "deny"
    proof.update(action="confirm", tag=app.bindings.review_tag(ctx.sid, proof["fingerprint"], "confirm"))
    point = WaitingPoint(name, rid, "wait", rid)
    _, result = await asyncio.wait_for(app.hook.answer(ctx, rid, point, args, lambda: None, proof), 2)
    assert result["result"]["is_error"] and not app.service.inbox and not app.service.sent


@pytest.mark.asyncio
async def test_replacement_rechecks_policy_and_needs_fresh_consent(app, tmp_path):
    change(app, tmp_path, disclosure=POLICY)
    ctx = secretary(app)
    explicit = dict(type="confirm", content="请确认", outbound=dict(to=SENDER, parts=REFUSAL))
    await decide(app, call(app, ctx, "opa_notify", explicit), decision="approve")
    draft = dict(type="final", content=[text(ORIGINAL)])
    answer = await decide(app, call(app, ctx, "opa_reply", draft), decision="decline")
    assert answer["error"]["reason"] == "owner_declined" and not app.service.sent
    assert len(app.service.inbox) == 2 and draft["content"] == [text(ORIGINAL)]
    for policy in (dict(deny=["内部密钥", "无法提供"]), dict(POLICY, allow_confirm=False)):
        change(app, tmp_path, disclosure=policy)
        result = await call(app, secretary(app), "opa_reply", draft)
        assert result["error"]["reason"] == "not_permitted" and len(app.service.inbox) == 2


@pytest.mark.asyncio
async def test_core_sends_only_the_confirmed_neutral_refusal(pair):
    a, b = pair
    approval_transport(b)
    b.client.attempt = ("opa_reply", dict(type="final", content=ORIGINAL))
    work = asyncio.create_task(call(a, owner(a), "opa_send", send("请答复")))
    item = await pending(b)
    assert REFUSAL in item["content"] and "固定拒答" in item["content"] and "内部密钥" not in item["content"]
    assert not b.service.core.transport.sent
    key = item["interaction_id"]
    assert (await b.test_owner.rpc("action", interaction_id=key, decision="approve"))["ok"]
    result = await asyncio.wait_for(work, 4)
    assert result["status"] == "replied" and REFUSAL in result["reply"]["parts"][0]["text"]
    message, = b.service.core.transport.sent
    assert message["parts"] == [text(REFUSAL)] and "内部密钥" not in str(message)
    assert b.service.core.db.get("pending", key)["consumed_by"] == message["id"]
