import pytest
from jsonschema import Draft202012Validator

from opa_tool_common.collaboration.extended.schema import result
from opa_tool_common.schemas import tool_specs


def notify_parameters():
    return next(spec['function']['parameters'] for spec in tool_specs('secretary')
                if spec['function']['name'] == 'opa_notify')


def test_notify_exposes_root_properties_to_model_provider():
    parameters = notify_parameters()
    assert {'purpose', 'summary', 'action', 'content'} <= parameters.get('properties', {}).keys()
    assert parameters['properties']['purpose'] == {'type': 'string', 'enum': ['action', 'reply']}


@pytest.mark.parametrize('arguments, valid', [
    ({'purpose': 'action', 'summary': 'Approve export',
      'action': {'tool': 'export', 'params': {}}}, True),
    ({'purpose': 'reply', 'summary': 'Approve reply',
      'content': [{'type': 'text', 'text': 'Approved'}]}, True),
    ({'purpose': 'action', 'summary': 'Missing action'}, False),
    ({'purpose': 'reply', 'summary': 'Missing reply'}, False),
    ({'purpose': 'reply', 'summary': 'Mixed payload',
      'content': [{'type': 'text', 'text': 'Approved'}],
      'action': {'tool': 'export', 'params': {}}}, False),
    ({'purpose': 'other', 'summary': 'Unknown purpose'}, False),
])
def test_notify_preserves_action_and_reply_contract(arguments, valid):
    assert Draft202012Validator(notify_parameters()).is_valid(arguments) is valid


@pytest.mark.parametrize("receipt", ["accepted", "duplicate"])
@pytest.mark.parametrize("kind,state", [("ask", "input_required"), ("final", "completed")])
def test_reply_needs_matching_receipt_and_task_state(kind, state, receipt):
    args = dict(type=kind, content="答复")
    payload = dict(receipt=receipt, task_state=state)
    assert result("opa_reply", args, payload) == payload
    wrong = "completed" if kind == "ask" else "input_required"
    with pytest.raises(PermissionError):
        result("opa_reply", args, dict(payload, task_state=wrong))
    with pytest.raises(ValueError):
        result("opa_reply", args, dict(payload, receipt="pending"))
