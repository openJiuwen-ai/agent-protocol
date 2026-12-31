"""Public entry point for collaboration tasks and the legacy delivery types."""
from .core import OPAService

__all__ = [
    "OPAService", "LegacyOPAService", "DeliveryRouter", "ReversibleDelivery", "Task", "PendingDecision",
]


def __getattr__(name):
    if name in __all__ and name != "OPAService":
        from . import legacy

        return getattr(legacy, name)
    raise AttributeError(name)
