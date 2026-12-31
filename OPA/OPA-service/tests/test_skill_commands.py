"""The command interface must work without a booking plugin or an application-specific parser."""
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from opa_service.legacy import LegacyOPAService
from opa_service.task_view import external_text


@pytest.mark.asyncio
async def test_unrelated_skill_is_scoped_by_identity_and_never_generates_messages(tmp_path, monkeypatch):
    root = tmp_path / "counter"
    (root / "scripts").mkdir(parents=True)
    data = tmp_path / "data"
    data.mkdir()
    files = {
        "SKILL.md": b"Count characters.",
        "scripts/count.py": b"""import json, os, sys
call = json.load(sys.stdin)
assert 'INHERITED_PRIVATE' not in os.environ
assert call['approved'] is False
print(json.dumps(dict(length=len(call['args']['value']), requester=call['requester'])))
""",
    }
    for name, content in files.items():
        (root / name).write_bytes(content)
    revision = sha256(b"".join(k.encode()+b"\0"+v for k, v in sorted(files.items()))).hexdigest()
    rule = dict(script="count.py", subcommand="count", allowed_args=["value"], access="read")
    grant = dict(role="secretary", owner="bob", requester="alice", skill="counter", commands=[rule])
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(dict(default="deny", organization="org", revision=revision,
                                    workspaces={"bob":"data"}, grants=[grant])))
    monkeypatch.setenv("INHERITED_PRIVATE", "not-for-script")
    monkeypatch.setenv("OPA_SECRETARY_PERMISSIONS", str(path))
    monkeypatch.setenv("OPA_SECRETARY_OWNER", "bob")
    monkeypatch.setenv("OPA_TEST_ORG", "org")
    monkeypatch.setenv("OPA_SECRETARY_SKILL_DIR", str(root))
    svc = LegacyOPAService(None, None)
    svc.messaging = SimpleNamespace(send=AsyncMock())
    task = svc.open_incoming_task("alice", "bob")
    auth = dict(session="opa-"+task, user="bob", token="token")
    svc.bind_secretary(**auth, task_id=task)
    svc.bind_request(**auth, text=external_text("帮我数一下字数", kind="request", sender="alice", task=task))
    assert svc.allows_commands(**auth)
    assert svc.command_guide(**auth) == ""
    args = dict(skill="counter", script="count.py", subcommand="count", args={"value":"测试！"})
    assert await svc.dispatch(**auth, tool="run_skill_command", arguments=args) == {"length":3, "requester":"alice"}
    assert svc._tasks[task].turn_output is None
    svc.messaging.send.assert_not_awaited()
    with pytest.raises(PermissionError):
        await svc.dispatch(**auth, tool="run_skill_command", arguments=dict(args, script="../count.py"))
    with pytest.raises(PermissionError):
        await svc.dispatch(**auth, tool="opa_send", arguments={})
    text = "一共三个字符，还需要统计其他内容吗？"
    await svc.dispatch(**auth, tool="opa_ask", arguments={"question": text})
    assert svc._tasks[task].turn_output["question"] == text
    assert not svc.allows_commands(**auth)
    svc.unbind_secretary(auth["session"], "bob")
