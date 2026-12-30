# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Protocol compatibility matrix and opt-in envelope boundary validation.

This module stays dependency-free (standard library only). The existing
``E2AEnvelope.from_dict`` / ``E2AResponse.from_dict`` parsers deliberately
remain permissive for legacy payloads; callers that need strict producer-side
contract checks can call the validators here.
"""

from __future__ import annotations

import json
import re
from typing import Any

from e2a.constants import (
    E2A_RESPONSE_KINDS,
    E2A_RESPONSE_STATUS_FAILED,
    E2A_RESPONSE_STATUS_IN_PROGRESS,
    E2A_RESPONSE_STATUS_SUCCEEDED,
    E2A_SOURCE_PROTOCOL_A2A,
    E2A_SOURCE_PROTOCOL_ACP,
    E2A_SOURCE_PROTOCOL_E2A,
)
from e2a.models import E2A_PROTOCOL_VERSION


E2A_SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (E2A_PROTOCOL_VERSION,)
E2A_PROTOCOL_COMPATIBILITY: dict[str, tuple[str, ...]] = {
    E2A_PROTOCOL_VERSION: (E2A_PROTOCOL_VERSION,),
}
E2A_SOURCE_PROTOCOL_VALUES: tuple[str, ...] = (
    E2A_SOURCE_PROTOCOL_E2A,
    E2A_SOURCE_PROTOCOL_ACP,
    E2A_SOURCE_PROTOCOL_A2A,
)
E2A_RESPONSE_STATUS_VALUES: tuple[str, ...] = (
    E2A_RESPONSE_STATUS_SUCCEEDED,
    E2A_RESPONSE_STATUS_FAILED,
    E2A_RESPONSE_STATUS_IN_PROGRESS,
)

DEFAULT_MAX_DEPTH = 32
DEFAULT_MAX_BYTES = 1024 * 1024
_TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")


def _is_valid_traceparent(value: Any) -> bool:
    if not isinstance(value, str) or not _TRACEPARENT_RE.fullmatch(value):
        return False
    version, trace_id, parent_id, flags = value.split("-")
    if version == "ff":
        return False
    if trace_id == "0" * 32 or parent_id == "0" * 16:
        return False
    # Version 00 defines only the sampled flag (bit 0); reserved bits must be 0.
    if version == "00" and int(flags, 16) & ~0x01:
        return False
    return True


def is_supported_e2a_protocol_version(version: Any) -> bool:
    return isinstance(version, str) and version in E2A_SUPPORTED_PROTOCOL_VERSIONS


def compatible_e2a_protocol_versions(version: str) -> tuple[str, ...]:
    return E2A_PROTOCOL_COMPATIBILITY.get(version, ())


def _json_depth(value: Any, depth: int = 0, max_depth: int = DEFAULT_MAX_DEPTH) -> int:
    if depth > max_depth:
        raise ValueError(f"E2A payload exceeds max depth {max_depth}")
    if isinstance(value, dict):
        return max((_json_depth(v, depth + 1, max_depth) for v in value.values()), default=depth)
    if isinstance(value, (list, tuple)):
        return max((_json_depth(v, depth + 1, max_depth) for v in value), default=depth)
    return depth


def _require_non_empty_str(data: dict[str, Any], field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def validate_e2a_envelope_contract(
    data: Any,
    *,
    require_method: bool = True,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Validate an E2A request envelope against producer-side boundary rules."""
    if not isinstance(data, dict):
        raise ValueError("E2A envelope must be a JSON object")
    version = data.get("protocol_version")
    if not isinstance(version, str) or not version:
        raise ValueError("protocol_version must be a non-empty string")
    if not is_supported_e2a_protocol_version(version):
        raise ValueError(f"unsupported protocol_version: {version}")
    _require_non_empty_str(data, "request_id")
    if require_method:
        method = _require_non_empty_str(data, "method")
        if method == "ext":
            _require_non_empty_str(data, "ext_method")
    provenance = data.get("provenance")
    if provenance is not None:
        if not isinstance(provenance, dict):
            raise ValueError("provenance must be an object")
        source = provenance.get("source_protocol")
        if source is not None and source not in E2A_SOURCE_PROTOCOL_VALUES:
            raise ValueError(f"unsupported provenance.source_protocol: {source}")
    params = data.get("params", {})
    if params is not None and not isinstance(params, dict):
        raise ValueError("params must be an object")
    traceparent = data.get("traceparent")
    if traceparent is not None and not _is_valid_traceparent(traceparent):
        raise ValueError("traceparent must match W3C trace context format")
    try:
        serialized = json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("E2A envelope must be JSON-serializable without NaN/Infinity") from exc
    if len(serialized.encode("utf-8")) > max_bytes:
        raise ValueError(f"E2A envelope exceeds max size {max_bytes} bytes")
    _json_depth(data, max_depth=max_depth)
    return data


def validate_e2a_response_contract(
    data: Any,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Validate an E2A wire response frame against protocol boundaries."""
    if not isinstance(data, dict):
        raise ValueError("E2A response must be a JSON object")
    version = data.get("protocol_version")
    if not isinstance(version, str) or not is_supported_e2a_protocol_version(version):
        raise ValueError(f"unsupported protocol_version: {version}")
    response_kind = _require_non_empty_str(data, "response_kind")
    if response_kind not in E2A_RESPONSE_KINDS:
        raise ValueError(f"unsupported response_kind: {response_kind}")
    status = data.get("status", E2A_RESPONSE_STATUS_IN_PROGRESS)
    if status not in E2A_RESPONSE_STATUS_VALUES:
        raise ValueError(f"unsupported status: {status}")
    sequence = data.get("sequence", 0)
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise ValueError("sequence must be a non-negative integer")
    for required in ("request_id", "response_id"):
        if required in data and data[required] is not None:
            _require_non_empty_str(data, required)
    try:
        serialized = json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("E2A response must be JSON-serializable without NaN/Infinity") from exc
    if len(serialized.encode("utf-8")) > max_bytes:
        raise ValueError(f"E2A response exceeds max size {max_bytes} bytes")
    _json_depth(data, max_depth=max_depth)
    return data


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_DEPTH",
    "E2A_PROTOCOL_COMPATIBILITY",
    "E2A_RESPONSE_STATUS_VALUES",
    "E2A_SOURCE_PROTOCOL_VALUES",
    "E2A_SUPPORTED_PROTOCOL_VERSIONS",
    "compatible_e2a_protocol_versions",
    "is_supported_e2a_protocol_version",
    "validate_e2a_envelope_contract",
    "validate_e2a_response_contract",
]
