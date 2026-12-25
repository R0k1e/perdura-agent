"""A call whose request no commit carries yet.

Its row is first written together with its start. Until then the checks that run
for the call read the Context as if the request were recorded, and whatever the
call has to commit before it starts, such as an approval card, writes the
request first. The view is seen by the task of the call alone.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from perdura.kernel.context.state import (
    ContextState,
    CurrentContextState,
    held_operations,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallRequest,
    decide_record_request,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.primitive.identities import ContextId
from pydantic import BaseModel


class UnrecordedCall:
    def __init__(self, request: RecordSyscallRequest) -> None:
        self.request = request
        self.recorded = False
        self._seen: tuple[ContextState, ContextState] | None = None

    def view(self, state: ContextState) -> ContextState:
        """`state` with this call requested, while no commit has written it."""

        if self.recorded or state.record.context_id != self.request.context_id:
            return state
        if self._seen is not None and self._seen[0] is state:
            return self._seen[1]
        operations = held_operations(state)
        for message in decide_record_request(self.request, origin_is_active=True):
            operations = reduce_syscall_message(operations, message)
        # A current view refuses copies of its history fields; one added
        # unsettled row reads none of that history.
        copy = (
            BaseModel.model_copy
            if isinstance(state, CurrentContextState)
            else ContextState.model_copy
        )
        seen = copy(state, update={"operations": operations})
        self._seen = (state, seen)
        return seen

    async def record_before(
        self,
        command: Command,
        submit: Callable[[ContextId, Command], Awaitable[object]],
    ) -> None:
        """Write the request before anything else this call commits."""

        if self.recorded or command.name == RECORD_OPERATION:
            return
        operation_id = self.request.operation_id
        await submit(
            self.request.context_id,
            Command(
                command_id=derive_syscall_command_id(operation_id, "request"),
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=operation_id,
                    occurred_at=self.request.occurred_at,
                    request=self.request,
                ),
            ),
        )
        self.recorded = True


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
