"""Own asyncio tasks spawned during a managed Code submission."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, MutableMapping
from contextvars import Context
from typing import Protocol, TypedDict, Unpack, runtime_checkable

from perdura.abi.tool.submitted_handle import (
    SubmittedHandle,
)


def bind_submitted_handles(ns: MutableMapping[str, object]) -> None:
    """Name each committed submission's Handle itself in the shared namespace."""

    for name, value in tuple(ns.items()):
        if isinstance(value, SubmittedHandle) and value.submitted:
            ns[name] = value.resolved()


class TaskOptions(TypedDict, total=False):
    context: Context | None
    name: str | None
    eager_start: bool


class CodeTask(asyncio.Task[object]):
    """Keep the Agent's coroutine visible across the portal and its waiters
    visible after asyncio clears the callback list.
    """

    def __init__(
        self,
        coroutine: Coroutine[object, object, object],
        *,
        loop: asyncio.AbstractEventLoop,
        **kwargs: Unpack[TaskOptions],
    ) -> None:
        self._program = coroutine
        self._waiters = 0
        super().__init__(coroutine, loop=loop, **kwargs)

    def get_coro(self) -> Coroutine[object, object, object]:
        return self._program

    def __repr__(self) -> str:
        return f"{super().__repr__()} for {self._program!r}"

    def add_done_callback(
        self,
        fn: Callable[[asyncio.Future[object]], object],
        /,
        *,
        context: Context | None = None,
    ) -> None:
        if not self.done():
            self._waiters += 1
        super().add_done_callback(fn, context=context)

    def remove_done_callback(
        self, fn: Callable[[asyncio.Future[object]], object], /
    ) -> int:
        removed = super().remove_done_callback(fn)
        self._waiters -= removed
        return removed

    @property
    def waited_for(self) -> bool:
        return self._waiters > 0


@runtime_checkable
class TaskFactory(Protocol):
    def __call__(
        self,
        event_loop: asyncio.AbstractEventLoop,
        coroutine: Coroutine[object, object, object],
        /,
        **kwargs: Unpack[TaskOptions],
    ) -> asyncio.Future[object]: ...
