"""The recorded calls of one Context, asked as its rows are asked."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.rows import RowKind
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId
from pydantic import BaseModel


class RecordedCalls:
    """Calls with any recorded times, looked up as the product looks them up."""

    def __init__(self, *records: NativeOperationRecord) -> None:
        self._records = records

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        del context_id
        return question(cast(ContextRows, self))

    def get(
        self, kind: RowKind[BaseModel], operation_id: str
    ) -> NativeOperationRecord | None:
        assert kind.name == OPERATION.name
        return next(
            (item for item in self._records if str(item.operation_id) == operation_id),
            None,
        )

    def where(
        self, kind: RowKind[BaseModel], lookup: str, value: str
    ) -> tuple[NativeOperationRecord, ...]:
        assert kind.name == OPERATION.name
        return tuple(
            item
            for item in self._records
            if (lookup, value) in kind.lookup_values(item)
        )
