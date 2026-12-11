"""Which Context the work a task runs on the event loop belongs to.

A Context's writer serves every Command of that Context from one task. Binding
the Context to that task lets an observer on another thread, such as the event
loop watchdog, name the Context whose work holds the loop: it reads the binding
from the context variables of the task the loop is running.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar

from perdura.primitive.identities import ContextId

_LOOP_WORK_CONTEXT: ContextVar[ContextId | None] = ContextVar(
    "loop_work_context", default=None
)


@contextmanager
def loop_work_of(context_id: ContextId) -> Iterator[None]:
    """Attribute the current task's loop work to one Context while held."""

    token = _LOOP_WORK_CONTEXT.set(context_id)
    try:
        yield
    finally:
        _LOOP_WORK_CONTEXT.reset(token)


def loop_work_context(task_context: Context) -> ContextId | None:
    """The Context a task's work is attributed to, read from its variables."""

    return task_context.get(_LOOP_WORK_CONTEXT)


__all__ = ["loop_work_context", "loop_work_of"]
