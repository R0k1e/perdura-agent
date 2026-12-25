"""Public MessageLog test helper for definition-level committed Message batches."""

from perdura.abi.notice.message import Message
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.messaging.command import Command, CommandFingerprint
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    ConcurrentWriterDetected,
)
from perdura.kernel.messaging.rows import RowStore, Transaction
from perdura.primitive.identities import CommandId, CommandName, LogPosition
from pydantic import BaseModel, ConfigDict


class _NoInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


async def commit_messages(
    message_log: SQLiteMessageLog,
    *,
    command_id: CommandId,
    command_fingerprint: CommandFingerprint,
    expected_position: LogPosition,
    messages: tuple[Message, ...],
) -> AppendReceipt:
    """Commit Messages without changing any object of the store."""

    def append(store: RowStore, position: LogPosition) -> Transaction:
        if position != expected_position:
            raise ConcurrentWriterDetected(
                expected_position=expected_position, actual_position=position
            )
        tx = Transaction(store, position)
        for message in messages:
            tx.append(message)
        return tx

    command = Command(
        command_id=command_id,
        name=CommandName("tests.commit_messages"),
        data=_NoInput(),
    )
    committed = await message_log.execute(command, command_fingerprint, append)
    return committed.receipt


__all__ = ["commit_messages"]
