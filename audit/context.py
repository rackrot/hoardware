"""Shared actor contract: who is performing the current write (docs/PLAN.md 2.6)."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class ActorContext:
    """Plain values only, so the recorder never touches the ORM to learn the actor."""

    user_id: int | None
    username: str
    token_id: int | None
    token_name: str
    source: str
    read_only: bool
    request_id: str = ""
    request_hash: str = ""


SYSTEM_ACTOR = ActorContext(None, "system", None, "", "system", False)

_current: ContextVar[ActorContext | None] = ContextVar("audit_actor", default=None)


def actor() -> ActorContext:
    return _current.get() or SYSTEM_ACTOR


@contextmanager
def use_actor(ctx: ActorContext) -> Iterator[ActorContext]:
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)
