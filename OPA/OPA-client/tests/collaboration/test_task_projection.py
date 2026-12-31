from types import SimpleNamespace as NS

import pytest

from opa_tool.jiuwenswarm.collaboration import task_window


def test_restores_prior_tasks_and_keeps_only_verified_host_additions():
    a, b = "a" * 64, "b" * 64
    def message(text, host=False):
        return NS(role="user", content=text, metadata={"_openjiuwen_prompt_attachment_history": host})
    other, current = message("[opa-segment:" + a + "]"), message("[opa-segment:" + b + "]")
    attachment = message("host", True)
    rows = [other, current, attachment]
    def update(messages):
        rows[:] = messages
    ctx = NS(extra={}, inputs=NS(model_context=NS(get_messages=lambda: list(rows), set_messages=update)))
    task_window.select(ctx, b)
    assert rows == [current, attachment]
    added = message("new", True)
    rows.append(added)
    task_window.restore(ctx)
    assert rows == [other, current, attachment, added]
    task_window.select(ctx, b)
    rows.append(message("unverified"))
    with pytest.raises(PermissionError):
        task_window.restore(ctx)
    with pytest.raises(PermissionError):
        task_window.select(ctx, b)
