"""Private OPA Client types shared by the Gateway, Work sessions and CoreAdapter.

The adapter translates these objects into OPAService.dispatch(request, context).
No Client type is imported by the Service or sent as a wire envelope.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, TypeAlias, TypedDict

JSONObject: TypeAlias = dict[str, object]
Role: TypeAlias = Literal["owner", "secretary"]
ToolName: TypeAlias = Literal["opa_find", "opa_send", "opa_reply", "opa_task", "opa_notify", "opa_close"]


ActivationReason: TypeAlias = Literal[
    "activation_timeout",
    "identity_unresolved",
    "binding_replaced",
    "session_expired",
    "credentials_invalid",
    "activation_cancelled",
    "activation_unknown",
    "connection_lost",
    "relay_unavailable",
    "lease_expired",
    "center_unavailable",
    "activation_failed",
]

class ServiceConfig(TypedDict):
    organization: str
    service_name: str
    registry_url: str
    relay_base_url: str
    ca_file: str | None
    state_directory: str
    state_protection_ref: str
    disclosure_policy_ref: str
    key_store_ref: str | None
    policy_refs: dict[str, dict[str, str]]


@dataclass(frozen=True, kw_only=True)
class LoginRequest:
    username: str
    password: str = field(repr=False)
    agents: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class LoginContext:
    web_connection_id: str
    login_attempt_id: str


@dataclass(frozen=True, kw_only=True)
class LoginResult:
    binding_ref: str = field(repr=False)
    agents: tuple[str, ...]
    session_expires_at: datetime


@dataclass(frozen=True, kw_only=True)
class Principal:
    org: str
    username: str
    user_revision: str
    agent: str  # Agent.name，非 Message.to


@dataclass(frozen=True, kw_only=True)
class E2ASource:
    agent: str
    connection_id: str
    generation: int
    target_ref: str  # 实际 Source.target 的本地引用


@dataclass(frozen=True, kw_only=True)
class ConnectionEvent:
    event: Literal["ready", "replaced", "disconnected", "cancel_pending", "get_state"]


@dataclass(frozen=True, kw_only=True)
class ConnectionContext:
    binding_ref: str = field(repr=False)
    source: E2ASource | LoginContext  # cancel_pending 和 get_state 携带原 LoginContext


@dataclass(frozen=True, kw_only=True)
class ActiveConnection:
    binding_ref: str = field(repr=False)
    source: E2ASource
    principal: Principal


@dataclass(frozen=True, kw_only=True)
class ConnectionResult:
    status: Literal["applied", "duplicate", "stale", "snapshot"]
    state: Literal["pending", "active", "suspended", "closed"]
    state_version: int
    active: tuple[ActiveConnection, ...] = ()
    reason: ActivationReason | None = None


@dataclass(frozen=True, kw_only=True)
class PolicyStamp:
    policy_ref: str
    revision: str
    restriction_epoch: int


@dataclass(frozen=True, kw_only=True)
class ExecutionGuard:
    connection: ActiveConnection
    policy: PolicyStamp
    conversation_expires_at: datetime


@dataclass(frozen=True, kw_only=True)
class ConversationBinding:
    principal: Principal  # 本端已激活的接待主体
    conversation_id: str
    card_name: str
    policy_ref: str


@dataclass(frozen=True, kw_only=True)
class VerifiedRequest:
    origin: Role
    message: JSONObject = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class SessionRef:
    org: str
    agent: str
    card_name: str
    conversation_id: str
    session: str
    role: Literal["secretary"] = "secretary"


@dataclass(frozen=True, kw_only=True)
class TurnRef:
    turn_id: str
    conversation_id: str
    card_name: str
    task: str
    message_id: str
    origin: Role  # 上游来件角色


@dataclass(frozen=True, kw_only=True)
class ToolRequest:
    tool_name: ToolName
    arguments: JSONObject = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class ToolContext:
    connection: ActiveConnection
    session_id: str
    role: Role  # 当前执行角色
    call_id: str
    envelope_request_id: str
    request_id: str
    interrupt_id: str
    turn: TurnRef | None  # 主人必须为 None，秘书必须有可信轮次
    tool_call_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class ToolResult:
    payload: JSONObject = field(repr=False)


class ContractError(Exception):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


# Web method names and their Service dispatch request types.
WEB_REQUESTS = {"snapshot": "snapshot", "action": "decision", "status": "delivery_status",
                "grants": "grants", "revoke": "revoke", "receptions": "receptions", "close_local": "close_local"}


@dataclass(frozen=True, kw_only=True)
class SessionEndContext:
    """Gateway evidence of a successful authenticated host Session deletion."""
    connection: ActiveConnection
    session_id: str


@dataclass(frozen=True, kw_only=True)
class WebContext:
    """Constructed only from the authenticated socket and the active connection."""
    connection: ActiveConnection
    web_connection_id: str


@dataclass(frozen=True, kw_only=True)
class VerifiedTaskPage(ToolResult):
    """Private CoreAdapter result. Only payload is ever exposed to the model."""
    request_text: tuple[str, ...] = field(repr=False)
    missing: tuple[dict, ...] = field(repr=False)
    deadline: float
