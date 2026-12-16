"""Own asyncio tasks spawned during a managed Code submission."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from contextvars import Context, ContextVar
from typing import Any, TypedDict, Unpack


class _TaskOptions(TypedDict, total=False):
    context: Context | None
    name: str | None
    eager_start: bool


@asynccontextmanager
async def managed_code_tasks() -> AsyncIterator[None]:
    """Drain Code-owned children before exposing the next namespace state."""
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    owning_scope = ContextVar("managed_code_task_scope", default=False)
    tasks: set[asyncio.Future[object]] = set()

    def create_task(
        event_loop: asyncio.AbstractEventLoop,
        coroutine: Coroutine[Any, Any, object],
        **kwargs: Unpack[_TaskOptions],
    ) -> asyncio.Future[object]:
        context = kwargs.get("context")
        owned = owning_scope.get() or (
            context is not None and context.get(owning_scope, False)
        )
        task = (
            asyncio.Task(coroutine, loop=event_loop, **kwargs)
            if previous_factory is None
            else previous_factory(event_loop, coroutine, **kwargs)
        )
        if owned:
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return task

    token = owning_scope.set(True)
    loop.set_task_factory(create_task)
    try:
        yield
    finally:
        try:
            # A cancelled child can start more cleanup tasks. Drain until no
            # owned task still needs the submission's runtime context.
            while pending := tuple(task for task in tasks if not task.done()):
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            loop.set_task_factory(previous_factory)
            owning_scope.reset(token)
