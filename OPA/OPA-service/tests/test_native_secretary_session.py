from unittest.mock import Mock

from opa_service.legacy import LegacyOPAService


def test_native_secretary_session_is_saved_after_creation():
    store = Mock()
    service = LegacyOPAService(None, None, state_store=store)
    task = service.open_incoming_task("alice1", "bob1")
    assert service._tasks[task].secretary_session is None
    service._tasks[task].secretary_session = "native-session"
    service.save_incoming_task(task)
    assert store.save_task.call_args.args[-1]["secretary_session"] == "native-session"


def test_original_gateway_constructor_and_delivery_types_remain_compatible():
    from opa_service import legacy, service

    store = Mock()
    original = service.OPAService(None, None, state_store=store)
    assert isinstance(original, LegacyOPAService)
    task = original.open_incoming_task("alice1", "bob1")
    original.save_incoming_task(task)
    assert store.save_task.called
    for name in ("LegacyOPAService", "DeliveryRouter", "ReversibleDelivery", "Task", "PendingDecision"):
        assert getattr(service, name) is getattr(legacy, name)
