"""Map service errors into the Gateway's OPATool result contract."""

from opa_service.directory import DirectoryUnavailable
from opa_service.messaging import TaskNotAwaitingInput
from opa_service.transport import Undelivered


def classify_tool_error(exc):
    if isinstance(exc, TaskNotAwaitingInput):
        return {"error": "invalid_task", "message": str(exc)}
    if isinstance(exc, DirectoryUnavailable):
        return {"error": "unreachable", "message": str(exc)}
    if isinstance(exc, Undelivered):
        return {"error": exc.reason, "message": "OPA delivery was not confirmed",
                "outcome_unknown": exc.outcome_unknown, "retry_after": exc.retry_after}
    return None
