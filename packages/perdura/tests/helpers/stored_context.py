"""The ports a use case has on a Context, answered by one real store."""

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import cast

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.messaging.row_commands import RowCommand
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import ContextStore


def all_files_heard(_context_id: ContextId) -> frozenset[str]:
    """No file watch of the Context fails now."""

    return frozenset()


class StoredContext:
    """A Context as its use cases reach it.

    Some ports put the caller before the Context and some do not, so a method
    here takes what was asked from the end and refuses another Context. Rows are
    stated with `open_context_store(path, *rows)` or by Commands; no answer is
    prepared by the test.
    """

    def __init__(
        self,
        store: ContextStore,
        *,
        commands: Mapping[CommandName, RowCommand[ContextTransaction]] | None = None,
        time: float = 0.0,
    ) -> None:
        self.store = store
        self.time = time
        self.submitted: list[Command] = []
        self._commands = dict(commands or {})

    async def read[AnswerT](self, *asked: object) -> AnswerT:
        *who, question = asked
        self._require(who)
        return await self.store.read(cast("Callable[[ContextRows], AnswerT]", question))

    def reading(self, context_id: object) -> AbstractAsyncContextManager[None]:
        self._require((context_id,))
        return nullcontext()

    async def now(self, *asked: object) -> ContextNow:
        self._require(asked)
        return await self.store.read(context_now)

    async def read_by_name(
        self, *asked: object, after: LogPosition, limit: int
    ) -> MessageLogPage:
        *who, name = asked
        self._require(who)
        return await self.store.log.read_by_name(
            cast("MessageName", name), after=after, limit=limit
        )

    async def get_message(self, *asked: object) -> PositionedMessage | None:
        *who, message_id = asked
        self._require(who)
        return await self.store.log.get(cast("MessageId", message_id))

    async def message(self, *asked: object) -> Message:
        found = await self.get_message(*asked)
        if found is None:
            raise LookupError(f"No such Message: {asked[-1]}")
        return found[2]

    async def read_command_receipt(self, *asked: object) -> CommandCommitReceipt | None:
        *who, command_id = asked
        self._require(who)
        return await self.store.log.read_command_receipt(cast("CommandId", command_id))

    async def submit(self, *sent: object, **_deadline: object) -> AppendReceipt:
        *who, last = sent
        self._require(who)
        command = cast("Command", last)
        self.submitted.append(command)
        committed = await self.store.run(
            self._commands,
            command.name,
            command.data,
            command_id=str(command.command_id),
        )
        return committed.receipt

    def command_time(self) -> OccurredAt:
        return OccurredAt(self.time)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    def hold(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    def _require(self, asked: Sequence[object]) -> None:
        for item in asked:
            if isinstance(item, str) and item != self.store.context_id:
                raise KeyError(item)
