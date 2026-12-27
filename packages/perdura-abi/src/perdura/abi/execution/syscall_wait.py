"""Syscalls that only wait, and the signal that their waiter stopped waiting.

A wait-only syscall reads state another Operation or a person produces; it has
no effect of its own. When the code awaiting one is cancelled, the sandbox
tells the Host, and the Host ends that read at once as cancelled. The awaited
Operation is untouched, and a later read can still return its result.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import partial
from threading import Thread
from typing import TYPE_CHECKING

if TYPE_CHECKING:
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

AUTHORIZATION_WAIT_LEFT_OPEN = "authorization_wait_left_open"
"""The error code of a call whose code ended while a person had not decided."""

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


SYSCALL_WAITS_FOR_APPROVAL = "syscall_waits_for_approval"
"""The message that tells the sandbox: a person decides on this call now."""

_person_asked: ContextVar[tuple[str, Callable[[], None]] | None] = ContextVar(
    "perdura_syscall_person_asked", default=None
)


@contextmanager
def bind_person_asked(tell: Callable[[], None], operation_id: str) -> Iterator[None]:
    """Let the call *operation_id*, handled in this scope, tell that it asked."""

    token = _person_asked.set((operation_id, tell))
    try:
        yield
    finally:
        _person_asked.reset(token)


def tell_person_asked(operation_id: str) -> None:
    """Tell the code of this call that it now waits for a person's approval."""

    bound = _person_asked.get()
    if bound is not None and bound[0] == operation_id:
        bound[1]()


_waits_for_others: ContextVar[Callable[[], None] | None] = ContextVar(
    "perdura_syscall_waits_for_others", default=None
)


@contextmanager
def bind_wait_for_others(tell: Callable[[], None]) -> Iterator[None]:
    """Hear when the call handled in this scope waits for what others do."""

    token = _waits_for_others.set(tell)
    try:
        yield
    finally:
        _waits_for_others.reset(token)


def tell_waits_for_others() -> None:
    """Tell that this call waits for a commit or for the secret store."""

    if (tell := _waits_for_others.get()) is not None:
        tell()


async def off_the_event_loop[T](call: Callable[[], T]) -> T:
    """Run a blocking call in its own thread, preserving the caller's context.

    The threads the Host shares are few, and its process ends only after them.
    """

    loop = asyncio.get_running_loop()
    answer: asyncio.Future[T] = loop.create_future()

    def settle(settled: Callable[[], None]) -> None:
        if not answer.done():
            settled()

    def run() -> None:
        try:
            settled = partial(answer.set_result, call())
        except BaseException as error:
            settled = partial(answer.set_exception, error)
        try:
            loop.call_soon_threadsafe(settle, settled)
        except RuntimeError:
            # The loop closed while the call went on: nobody asks any more.
            if not loop.is_closed():
                raise

    in_its_own_thread(run)
    tell_waits_for_others()
    return await answer


def in_its_own_thread(run: Callable[[], None]) -> None:
    Thread(
        target=copy_context().run, args=(run,), name="host-worker", daemon=True
    ).start()


_code_ended: ContextVar[tuple[str, anyio.Event] | None] = ContextVar(
    "perdura_syscall_code_ended", default=None
)


@contextmanager
def bind_code_end(event: anyio.Event, operation_id: str) -> Iterator[None]:
    """Let the call *operation_id*, handled in this scope, see that its code ended.

    That is when its own lines and tasks have ended: calls it submitted and
    does not await may still run.
    """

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
    "AUTHORIZATION_WAIT_LEFT_OPEN",
    "SYSCALL_WAITS_FOR_APPROVAL",
    "SYSCALL_WAIT_ABANDONED",
    "WAIT_ONLY_SYSCALLS",
    "bind_code_end",
    "bind_person_asked",
    "bind_wait_abandonment",
    "bind_wait_for_others",
    "bound_code_end",
    "bound_wait_abandonment",
    "in_its_own_thread",
    "off_the_event_loop",
    "tell_person_asked",
    "tell_waits_for_others",
]
