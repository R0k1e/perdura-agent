"""The awaitable an Agent holds when it calls an async visible call without await."""

from __future__ import annotations

from collections.abc import Awaitable, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NoReturn, Protocol


class UnawaitedCallError(TypeError, AttributeError):
    """An async visible call was used as if it were its own result.

    It is a ``TypeError`` because the Agent misused a value's type, and also an
    ``AttributeError`` because it is raised from attribute lookup: the runtime
    probes namespace values with ``getattr(value, name, default)`` and
    ``hasattr``, and a guard that is merely bound to a variable must read as an
    ordinary object to those probes. Only an unguarded touch surfaces it.
    """


class UnawaitedCallLedger(Protocol):
    """The pending calls of the block that is running now."""

    def register(self, guard: UnawaitedCallGuard, *, callee: str) -> None: ...

    def settle(self, guard: UnawaitedCallGuard) -> None: ...


_RUNNING_BLOCK_LEDGER: ContextVar[UnawaitedCallLedger | None] = ContextVar(
    "perdura_unawaited_call_ledger", default=None
)


@contextmanager
def recording_unawaited_calls(ledger: UnawaitedCallLedger) -> Iterator[None]:
    """Register every guard created while a block runs in that block's ledger."""

    token = _RUNNING_BLOCK_LEDGER.set(ledger)
    try:
        yield
    finally:
        _RUNNING_BLOCK_LEDGER.reset(token)


class UnawaitedCallGuard:
    """Stand in for the coroutine of one async visible Tool or Handle-method call.

    Awaiting the guard is awaiting the call. Reading any other attribute means
    the Agent treated the call's coroutine as its result, so the guard names the
    call and the missing ``await`` instead of the interpreter's anonymous
    ``'coroutine' object has no attribute``. It never starts, awaits or closes
    the call: an un-awaited call performs nothing, and touching this object
    does not change that. Created while a block runs, it is pending in that
    block's ledger until it is awaited.
    """

    __slots__ = ("_call", "_callee", "_ledger")

    def __init__(self, call: Awaitable[object], *, callee: str) -> None:
        self._call = call
        self._callee = callee
        self._ledger = _RUNNING_BLOCK_LEDGER.get()
        if self._ledger is not None:
            self._ledger.register(self, callee=callee)

    def __await__(self) -> Generator[object, None, object]:
        if self._ledger is not None:
            self._ledger.settle(self)
        return self._call.__await__()

    def __getattr__(self, name: str) -> NoReturn:
        if name.startswith("__") or name in self.__slots__:
            raise AttributeError(name)
        raise UnawaitedCallError(
            f"{self._callee}(...) is async: write 'await {self._callee}(...)'"
        )

    def __repr__(self) -> str:
        return f"<un-awaited call to {self._callee}>"


__all__ = [
    "UnawaitedCallError",
    "UnawaitedCallGuard",
    "UnawaitedCallLedger",
    "recording_unawaited_calls",
]
