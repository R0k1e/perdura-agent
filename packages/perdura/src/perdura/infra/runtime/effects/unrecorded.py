"""A call whose request no commit carries yet.

Its row is first written together with its start. Until then the checks that run
for the call read the Context as if the request were recorded, and whatever the
call has to commit before it starts, such as an approval card, writes the
request first. The view is seen by the task of the call alone.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from sys import maxsize

from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.rows import RowPage, RowStore, StoredRow
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.kernel.syscall.stages import operation_stages
from perdura.primitive.identities import ContextId


class _WithCall:
    """Stored rows, and after them the row this one call will have."""

    def __init__(self, stored: RowStore, call: NativeOperationRecord) -> None:
        self._stored = stored
        self._lookups = OPERATION.lookup_values(call)
        self._row = StoredRow(
            number=maxsize,
            kind=OPERATION.name,
            key=OPERATION.key(call),
            body=call.model_dump_json(by_alias=True),
        )

    def get(self, kind: str, key: str) -> StoredRow | None:
        if (kind, key) == (self._row.kind, self._row.key):
            return self._row
        return self._stored.get(kind, key)

    def named(self, kind: str, keys: Sequence[str]) -> Iterable[StoredRow]:
        return tuple(row for key in keys if (row := self.get(kind, key)) is not None)

    def select(self, kind: str, page: RowPage) -> Iterable[StoredRow]:
        rows = tuple(self._stored.select(kind, page))
        if kind != self._row.kind or page.before is not None or not self._is_on(page):
            return rows
        ordered = (self._row, *rows) if page.newest_first else (*rows, self._row)
        return ordered[: page.limit]

    def select_kinds(self, kinds: tuple[str, ...]) -> Iterable[StoredRow]:
        rows = tuple(self._stored.select_kinds(kinds))
        if self._row.kind not in kinds:
            return rows
        return (*rows, self._row)

    def kinds(self) -> Iterable[str]:
        return {*self._stored.kinds(), self._row.kind}

    def values(self, kind: str, lookup: str) -> Iterable[str]:
        own = (value for name, value in self._lookups if name == lookup)
        return (
            *self._stored.values(kind, lookup),
            *(own if kind == self._row.kind else ()),
        )

    def identities(self, kind: str) -> Iterable[str]:
        own = (self._row.key,) if kind == self._row.kind else ()
        return (*self._stored.identities(kind), *own)

    def count(self, kind: str, page: RowPage) -> int:
        own = kind == self._row.kind and self._is_on(page)
        return self._stored.count(kind, page) + own

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterable[tuple[int, str]]:
        own = ((self._row.number, self._row.key),)
        return (
            *self._stored.keys(kind, lookup),
            *(own if kind == self._row.kind and lookup in self._lookups else ()),
        )

    def lookups(self, kind: str, number: int) -> Iterable[tuple[str, str]]:
        if (kind, number) == (self._row.kind, self._row.number):
            return self._lookups
        return self._stored.lookups(kind, number)

    def _is_on(self, page: RowPage) -> bool:
        return (page.lookup is None or page.lookup in self._lookups) and not any(
            lookup in self._lookups for lookup in page.besides
        )

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        raise TypeError("Only a Command writes rows")

    def delete(self, kind: str, key: str) -> None:
        raise TypeError("Only a Command writes rows")


class UnrecordedCall:
    def __init__(self, request: RecordSyscallRequest) -> None:
        self.request = request
        self.recorded = False
        ((_requested, self._call),) = operation_stages(
            RecordOperation(
                operation_id=request.operation_id,
                occurred_at=request.occurred_at,
                request=request,
            ),
            None,
        )

    def view(self, context_id: ContextId, stored: RowStore) -> RowStore:
        """The rows with this call requested, while no commit has written it."""

        if self.recorded or context_id != self.request.context_id:
            return stored
        return _WithCall(stored, self._call)

    async def record_before(
        self,
        command: Command,
        submit: Callable[[ContextId, Command], Awaitable[object]],
    ) -> None:
        """Write the request before anything else this call commits.

        The stage that carries the request is the first of its call. A stage of
        this call without one, such as the note of an approval, stands on a
        request before it. A stage of another call says nothing about this one.
        """

        operation_id, stages = self.request.operation_id, command.data
        if self.recorded or (
            isinstance(stages, RecordOperation)
            and (stages.request is not None or stages.operation_id != operation_id)
        ):
            return
        await submit(
            self.request.context_id,
            Command(
                command_id=derive_syscall_command_id(operation_id, "request"),
                name=RECORD_OPERATION,
                data=self._requested(),
            ),
        )
        self.recorded = True

    def _requested(self) -> RecordOperation:
        return RecordOperation(
            operation_id=self.request.operation_id,
            occurred_at=self.request.occurred_at,
            request=self.request,
        )


_CALL: ContextVar[UnrecordedCall | None] = ContextVar(
    "perdura_unrecorded_call", default=None
)


def unrecorded_call() -> UnrecordedCall | None:
    return _CALL.get()


@contextmanager
def bind_unrecorded_call(call: UnrecordedCall) -> Iterator[None]:
    token = _CALL.set(call)
    try:
        yield
    finally:
        _CALL.reset(token)


__all__ = ["UnrecordedCall", "bind_unrecorded_call", "unrecorded_call"]
