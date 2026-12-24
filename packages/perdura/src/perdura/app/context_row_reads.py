"""Rows of a Context, read for the operator who calls."""

from collections.abc import Callable
from typing import Protocol

from perdura.app.application_boundary import BoundaryCallContext
from perdura.kernel.context.reads import ContextRows
from perdura.primitive.identities import ContextId


class OperatorRowReads(Protocol):
    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        """Refuse a caller who may not read this Context, or answer from its rows."""
        ...


__all__ = ["OperatorRowReads"]
