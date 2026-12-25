"""Rows of a Context, read for the operator who calls."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

from perdura.app.application_boundary import BoundaryCallContext
from perdura.kernel.context.reads import ContextRows
from perdura.primitive.identities import ContextId

_abandonable: ContextVar[bool] = ContextVar(
    "perdura_abandonable_row_reads", default=False
)


@contextmanager
def abandonable_reads() -> Iterator[None]:
    """Let the reads made here be left behind when their caller stops waiting.

    A stored read runs in a thread nothing can interrupt. Without this its
    caller waits for the thread, whatever its own time limit is.
    """

    token = _abandonable.set(True)
    try:
        yield
    finally:
        _abandonable.reset(token)


def reads_are_abandonable() -> bool:
    return _abandonable.get()


class OperatorRowReads(Protocol):
    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        """Refuse a caller who may not read this Context, or answer from its rows."""
        ...


__all__ = ["OperatorRowReads", "abandonable_reads", "reads_are_abandonable"]
