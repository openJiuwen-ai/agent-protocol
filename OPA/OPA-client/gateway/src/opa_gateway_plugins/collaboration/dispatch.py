"""Submit a tool exactly once and expose only the validated payload."""
from .contracts import ToolRequest, ToolResult
from .continuation import dispatch_send


async def dispatch_result(dispatch, name, arguments, context):
    """One submission per tool. No envelope probing, fallback dispatch or automatic retry."""
    request = ToolRequest(tool_name=name, arguments=arguments)
    if name == "opa_send":
        result = await dispatch_send(dispatch, request, context)
    else:
        result = await dispatch(request, context)
    if not isinstance(result, ToolResult) or not isinstance(result.payload, dict):
        raise ValueError("invalid tool result")
    return result


async def dispatch_tool(dispatch, name, arguments, context):
    return (await dispatch_result(dispatch, name, arguments, context)).payload
