"""Public MessageLog test helpers for definition-level committed Message batches."""

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.messaging.actor_current_state import ActorStateCommitPlan
from perdura.kernel.messaging.command import Command, CommandFingerprint
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    ConcurrentWriterDetected,
    MessageLog,
)
from perdura.kernel.messaging.rows import RowStore, Transaction
from perdura.primitive.identities import CommandId, CommandName, LogPosition
from pydantic import BaseModel, ConfigDict


class _NoInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


async def commit_messages(
    message_log: MessageLog,
    *,
    command_id: CommandId,
    command_fingerprint: CommandFingerprint,
    expected_position: LogPosition,
    messages: tuple[Message, ...],
) -> AppendReceipt:
    """Commit Messages without changing any object of the store."""

    if isinstance(message_log, SQLiteMessageLog) and (
        message_log.scope is MessageScope.INSTANCE
    ):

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
    materialization = await message_log.read_current_state()
    root = materialization.root
    if root is None:
        raise ValueError(
            "tests.helpers.message_log.commit_messages: current-state root is "
            "missing; "
            f"command_id={command_id!r} expected_position={expected_position}"
        )
    resulting_position = LogPosition(expected_position + len(messages))
    return await message_log.commit_batch(
        command_id=command_id,
        command_name=CommandName("tests.commit_messages"),
        command_fingerprint=command_fingerprint,
        messages=messages,
        state_plan=ActorStateCommitPlan(
            scope=root.scope,
            owner_id=root.owner_id,
            expected_position=expected_position,
            resulting_position=resulting_position,
            required_partitions=tuple(
                descriptor.partition for descriptor in root.partitions
            ),
            partition_deltas=(),
        ),
    )


__all__ = ["commit_messages"]
