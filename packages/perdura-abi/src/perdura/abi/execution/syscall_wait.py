"""Syscalls that only wait, and the signal that their waiter stopped waiting.

A wait-only syscall reads state another Operation or a person produces; it has
no effect of its own. When the code awaiting one is cancelled, the sandbox
tells the Host, and the Host ends that read at once as cancelled. The awaited
Operation is untouched, and a later read can still return its result.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import anyio

WAIT_ONLY_SYSCALLS: frozenset[str] = frozenset(
    {
        "operation.result.read",
        "communication.interaction_get",
        "communication.await_reply",
        "work.await_completion",
    }
)
"""The syscalls whose only work is waiting for something else to settle."""

SYSCALL_WAIT_ABANDONED = "syscall_wait_abandoned"
"""The sandbox message type, and the cancelled read's error code."""

_abandoned: ContextVar[anyio.Event | None] = ContextVar(
    "perdura_syscall_wait_abandoned", default=None
)


@contextmanager
def bind_wait_abandonment(event: anyio.Event) -> Iterator[None]:
    """Let the wait-only syscall handled in this scope see its waiter leave."""

    token = _abandoned.set(event)
    try:
        yield
    finally:
        _abandoned.reset(token)


def bound_wait_abandonment() -> anyio.Event | None:
    """The event set when this syscall's waiter stopped waiting, if bound."""

    return _abandoned.get()


_code_ended: ContextVar[tuple[str, anyio.Event] | None] = ContextVar(
    "perdura_syscall_code_ended", default=None
)


@contextmanager
def bind_code_end(event: anyio.Event, operation_id: str) -> Iterator[None]:
    """Let the call *operation_id*, handled in this scope, see that its code ended."""

    token = _code_ended.set((operation_id, event))
    try:
        yield
    finally:
        _code_ended.reset(token)


def bound_code_end(operation_id: str) -> anyio.Event | None:
    """The event set when the code that made the call *operation_id* ended, if bound.

    A server that a call starts keeps the scope of that call and serves other
    Operations after it: no code waits for those, so they find nothing here.

    Only a wait for a person's approval stops with it. The call itself stays
    open, and the approval continues it later. Any other call finishes.
    """

    bound = _code_ended.get()
    return None if bound is None or bound[0] != operation_id else bound[1]


__all__ = [
    "SYSCALL_WAIT_ABANDONED",
    "WAIT_ONLY_SYSCALLS",
    "bind_code_end",
    "bind_wait_abandonment",
    "bound_code_end",
    "bound_wait_abandonment",
]
