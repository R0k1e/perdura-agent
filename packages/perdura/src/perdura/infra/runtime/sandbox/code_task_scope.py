"""Own asyncio tasks spawned during a managed Code submission."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, MutableMapping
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


@runtime_checkable
class TaskFactory(Protocol):
    def __call__(
        self,
        event_loop: asyncio.AbstractEventLoop,
        coroutine: Coroutine[object, object, object],
        /,
        **kwargs: Unpack[TaskOptions],
    ) -> asyncio.Future[object]: ...
