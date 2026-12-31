"""JSON-RPC codec shared by HTTP and WebSocket bindings."""

import json

from .errors import ProtocolError, RPCError


def encode(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def decode(raw):
    def reject_constant(_):
        raise ValueError("Invalid JSON number")
    return json.loads(raw, parse_constant=reject_constant)


def response_result(raw: bytes, request_id: str) -> dict:
    try:
        response = decode(raw)
        if (not isinstance(response, dict) or response.get("jsonrpc") != "2.0"
                or response.get("id") != request_id
                or ("result" in response) == ("error" in response)):
            raise ValueError()
        if "error" in response:
            error = response["error"]
            if (not isinstance(error, dict) or type(error.get("code")) is not int
                    or not isinstance(error.get("message"), str)):
                raise ValueError()
            raise RPCError(error["code"], error["message"], error.get("data"))
        if not isinstance(response["result"], dict):
            raise ValueError()
        return response["result"]
    except (ValueError, TypeError, UnicodeError):
        raise ProtocolError("Malformed or mismatched JSON-RPC response") from None
