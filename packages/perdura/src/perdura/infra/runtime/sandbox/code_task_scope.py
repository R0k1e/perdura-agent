"""Own asyncio tasks spawned during a managed Code submission."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine, MutableMapping
from contextlib import asynccontextmanager
from contextvars import Context, ContextVar
from typing import Protocol, TypedDict, Unpack, runtime_checkable

from perdura.abi.tool.submitted_handle import (
    CURRENT_SUBMISSIONS,
    SubmittedHandle,
    settle_submissions,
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


@asynccontextmanager
async def managed_code_tasks() -> AsyncIterator[None]:
    """Drain Code-owned children before exposing the next namespace state."""
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    # asyncio forwards these keywords at runtime, including on 3.13, but
    # the loop's task factory type does not declare all forwarded options.
    if previous_factory is not None and not isinstance(previous_factory, TaskFactory):
        raise TypeError("The previous asyncio task factory is not callable")
    owning_scope = ContextVar("managed_code_task_scope", default=False)
    tasks: set[asyncio.Future[object]] = set()

    def create_task(
        event_loop: asyncio.AbstractEventLoop,
        coroutine: Coroutine[object, object, object],
        **kwargs: Unpack[TaskOptions],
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
    submissions: list[SubmittedHandle] = []
    submissions_token = CURRENT_SUBMISSIONS.set(submissions)
    loop.set_task_factory(create_task)
    try:
        yield
    finally:
        try:
            # A call that submits work commits before the scope ends, as the
            # submission is the call's own effect, not a child left running.
            await settle_submissions(submissions)
            # A cancelled child can start more cleanup tasks. Drain until no
            # owned task still needs the submission's runtime context.
            while pending := tuple(task for task in tasks if not task.done()):
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            loop.set_task_factory(previous_factory)
            CURRENT_SUBMISSIONS.reset(submissions_token)
            owning_scope.reset(token)
