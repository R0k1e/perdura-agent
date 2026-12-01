"""Public MessageLog test helpers for definition-level committed Message batches."""

from perdura.abi.notice.message import Message
from perdura.kernel.messaging.actor_current_state import ActorStateCommitPlan
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.message_log import AppendReceipt, MessageLog
from perdura.primitive.identities import CommandId, CommandName, LogPosition


async def commit_messages(
    message_log: MessageLog,
    *,
    command_id: CommandId,
    command_fingerprint: CommandFingerprint,
    expected_position: LogPosition,
    messages: tuple[Message, ...],
) -> AppendReceipt:
    """Commit Messages while retaining every materialized state partition."""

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
