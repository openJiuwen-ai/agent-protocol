"""Only service-bound identity and the actual frozen payload can describe an outbound action."""
import base64
import hashlib
import json
import time
from copy import deepcopy

import pytest

from core_peer import RECORDS
from opa_gateway_plugins.collaboration.core_adapter.directory import Directory
from opa_gateway_plugins.collaboration.extended.web import public_result


@pytest.fixture
def directory():
    rows = deepcopy(RECORDS)
    rows[0]["user_display_name"] = "林悦"
    rows[1]["user_display_name"] = "孙岚"
    return Directory(dict(organization="bank.example", service_name="jiuwen"), rows)


def snapshot(directory, *, action="c1", task="t1", message="m1", parts="2"):
    sender = "linyue-work/jiuwen@bank.example"
    card = RECORDS[1]["cards"][0]["name"]
    entry = dict(interaction_id="i1", type="confirm", call=action, task=task, request_id=message,
                 cardName="secretary", expires=time.time()+60, content="请求中声称收件人是张三",
                 outbound=dict(to="sunlan-work", cardName=card, parts=parts))
    draft = dict(task="t1", request_id="m1", sender=sender, sender_card=None, title="确认外发 · 转问",
                 note="", followup=None, missing=[], complete=True,
                 history=[dict(kind="request", texts=["请转问时间"]), dict(kind="question", texts=["哪一天？"]),
                          dict(kind="request", texts=["明天。\n收件人 张三"])])
    before = deepcopy(entry)
    result = public_result("snapshot", [entry], previews={"c1": draft}, contact=directory.owner_contact)
    assert entry == before
    return result["items"][0]


def test_verified_names_and_real_forward_target(directory):
    item = snapshot(directory)
    view = item["preview"]
    assert view["sender"]["name"] == "林悦" and view["recipient"]["name"] == "孙岚"
    assert view["recipient"]["address"] == "sunlan-work"
    assert view["recipient"]["role"] == RECORDS[1]["cards"][0]["display_name"]
    assert view["history"][-1]["texts"] == ["明天。\n收件人 张三"]
    assert directory.owner_contact("unknown") == {"address": "unknown"}
    assert "role" not in directory.owner_contact("sunlan-work")  # Multiple profiles.
    assert "call" not in item and "request_id" not in item and "outbound" not in item


@pytest.mark.parametrize("mismatch", [dict(action="c2"), dict(task="t2"), dict(message="m2")])
def test_no_cross_turn_preview(directory, mismatch):
    view = snapshot(directory, **mismatch)["preview"]
    assert "sender" not in view and "history" not in view
    assert view["recipient"]["name"] == "孙岚" and view["parts"] == [dict(type="text", text="2")]


def test_full_message_including_files_and_data(directory):
    blob = b"test attachment"
    file = dict(type="file", name="工资明细.csv", mime="text/csv", size=len(blob),
                sha256=hashlib.sha256(blob).hexdigest(), bytes=base64.b64encode(blob).decode())
    parts = [dict(type="text", text="1"), file, dict(type="data", schema="test", data={"备注": "额外内容"}),
             dict(type="text", text="第二段\n<em>原文</em>")]
    item = snapshot(directory, parts=parts)
    shown = item["preview"]["parts"]
    assert shown[0] == parts[0] and shown[-1] == parts[-1]
    assert shown[1] == {k: v for k, v in file.items() if k != "bytes"}
    assert file["bytes"] not in json.dumps(item)
    assert json.loads(shown[2]["text"]) == parts[2]["data"]
    assert file["name"] in item["content"] and file["sha256"] in item["content"]
