"""Adapter contracts. No Gateway or Agent Server imports."""
from __future__ import annotations

from typing import Awaitable, Callable, Protocol, TYPE_CHECKING

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

if TYPE_CHECKING:
    from .runtime import Context


Targets = tuple[str | tuple[str, str], ...]


def permitted(targets: Targets | None, agent: str, profile: str) -> bool:
    """A trusted grant may cover an Agent or just one of its Profiles."""
    if targets is None:
        return True
    if not isinstance(targets, tuple):
        raise TypeError("expected a tuple of trusted targets")
    return agent in targets or (agent, profile) in targets


class ConversationClosed(PermissionError):
    """A verified request targets a closed or expired conversation."""


class NotDelivered(Exception):
    """Transport guarantees no bytes reached the destination."""


class Center(Protocol):
    async def login(self, credentials: dict, connection: str) -> dict: ...
    async def heartbeat(self, agent: str, connection: str) -> None: ...
    async def public_key(self, agent: str, kid: str, *, requester: str, historical: bool = False) -> Ed25519PublicKey: ...
    async def resolve(self, sender: str, target: str, refresh: bool, profile_id: str | None = None) -> dict: ...
    async def resolve_route(self, sender: str, target: str, conversation_id: str) -> dict: ...
    async def find(self, sender: str, arguments: dict, targets: Targets | None) -> dict: ...


class Host(Protocol):
    async def run(self, context: Context, request: dict) -> None:
        """Open or resume by session and request_id, deduplicating replays."""
        ...

    async def recover(self, context: Context, request: dict, checkpoint: dict) -> str:
        """Read-only probe. Return not_started, resume, unknown, or unavailable for a lost interrupt."""
        ...

    async def resume(self, context: Context, request: dict) -> None:
        """Reattach to the original execution with the new claim. Never restart its effects."""
        ...

    async def followup(self, context: Context, event: dict) -> None:
        """Deliver a late child event once to the existing parent session, keyed by event ID."""
        ...

    async def close(self, agent: str, session: str) -> None: ...

    def authorize(self, context: Context, target: str, content: list | str | None) -> str | bool | None:
        """Raise or return False to deny. Return "confirm" to require one owner approval."""
        ...


class Transport(Protocol):
    ready: bool

    async def start(self, receive: Callable[[dict], Awaitable[dict | None]],
                    page: Callable[[dict], Awaitable[dict]]) -> None: ...
    async def stop(self) -> None: ...
    async def send(self, card: dict, message: dict) -> dict | None: ...
    async def sync(self, card: dict, query: dict) -> dict: ...
