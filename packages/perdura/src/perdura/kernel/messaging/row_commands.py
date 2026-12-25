"""One Command: its input model and the function that writes its rows."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import NamedTuple, Protocol

from perdura.abi.notice.message import require_closed_frozen_model_instance
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_refusal import (
    CommandDecisionRefused,
    CommandRefusal,
)
from perdura.kernel.messaging.command_registry import (
    CommandDefinitionNotFoundError,
    CommandFingerprint,
    hash_command_fingerprint,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowStore, Transaction
from perdura.primitive.identities import CommandName, LogPosition
from pydantic import BaseModel, ValidationError


def command_content(data: BaseModel) -> object:
    """What identifies a Command: its input without its append identity."""

    return data.model_dump(mode="json", exclude={"message_id", "occurred_at"})


@dataclass(frozen=True)
class RowCommand[TxT: Transaction]:
    """One Command: its input, its writes, and the content that identifies it.

    `content` is what the Command fingerprint covers. Stored receipts were
    written with it, so changing it makes an old retry look like another Command.
    """

    data: type[BaseModel]
    write: Callable[[TxT, BaseModel], None]
    content: Callable[[BaseModel], object]

    def fingerprint(self, command: Command) -> CommandFingerprint:
        return hash_command_fingerprint(
            name=command.name, content=self.content(command.data)
        )


def row_command[TxT: Transaction, DataT: BaseModel](
    model: type[DataT],
    write: Callable[[TxT, DataT], None],
    content: Callable[[DataT], object] = command_content,
) -> RowCommand[TxT]:
    """Declare a Command from a function over its exact input model."""

    def typed(data: BaseModel) -> DataT:
        return require_closed_frozen_model_instance(
            data, model_type=model, location="Command input"
        )

    return RowCommand(
        data=model,
        write=lambda tx, data: write(tx, typed(data)),
        content=lambda data: content(typed(data)),
    )


class CommittedCommand[TxT: Transaction](NamedTuple):
    """A Command's receipt, and its transaction unless this was a replay."""

    receipt: AppendReceipt
    transaction: TxT | None


class CommandStore(Protocol):
    async def execute[TxT: Transaction](
        self,
        command: Command,
        fingerprint: CommandFingerprint,
        run: Callable[[RowStore, LogPosition], TxT],
    ) -> CommittedCommand[TxT]: ...


async def execute_command[TxT: Transaction](
    store: CommandStore,
    commands: Mapping[CommandName, RowCommand[TxT]],
    command: Command,
    begin: Callable[[RowStore, LogPosition, Command], TxT],
) -> CommittedCommand[TxT]:
    """Run one Command in the store's write transaction and commit it.

    A Command id that already committed returns its receipt and runs nothing.
    A domain error refuses the request, and nothing is written. Rows that do not
    allow the Command, as after another writer changed them, refuse it with the
    type its transaction names; a malformed Command is a `CommandDecisionRefused`.
    """

    definition = commands.get(command.name)
    if definition is None:
        raise CommandDefinitionNotFoundError(
            f"No Command has this name; name={command.name!r}"
        )

    def untyped(error: Exception) -> CommandDecisionRefused:
        return CommandDecisionRefused(
            f"Command refused; command_id={command.command_id!r} "
            f"command_name={command.name!r} "
            f"cause={type(error).__name__}: {error}"
        )

    try:
        # The input is checked here, before any row is read.
        fingerprint = definition.fingerprint(command)
    except ValueError as error:
        raise untyped(error) from error

    def run(rows: RowStore, position: LogPosition) -> TxT:
        refusal: type[CommandRefusal] | None = None
        try:
            tx = begin(rows, position, command)
            refusal = tx.refusal
            definition.write(tx, command.data)
            if not tx.facts:
                raise ValueError("The Command changes nothing")
        except CommandRefusal:
            raise
        except (ValueError, LookupError) as error:
            if refusal is None or isinstance(error, ValidationError):
                raise untyped(error) from error
            raise refusal(str(error)) from error
        return tx

    return await store.execute(command, fingerprint, run)


__all__ = [
    "CommandStore",
    "CommittedCommand",
    "RowCommand",
    "command_content",
    "execute_command",
    "row_command",
]
