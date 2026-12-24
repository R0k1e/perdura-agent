"""The Messages the Context posted or received."""

from __future__ import annotations

from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import (
    ActorStatePartitionDelta,
    ActorStateRecordValue,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.primitive.identity_span import identical_prefix_length

CONTEXT_COMMUNICATION_MESSAGE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_MESSAGE,
    PostedCommunicationMessage,
    lambda item: actor_state_record_key(str(item.message_id)),
    retired="context.communication_message",
)


def _by_order(
    communication: CommunicationState, start: int = 0
) -> list[tuple[int, PostedCommunicationMessage]]:
    """The held Messages from `start` on, each with its order."""

    return [
        (communication.order_at(index), communication.messages[index])
        for index in range(start, len(communication.messages))
    ]


def _message_delta(
    previous: ContextState, resulting: ContextState
) -> ActorStatePartitionDelta | None:
    """The Message records one commit writes: what it posted or rewrote.

    Messages are only appended, at the next order, or rewritten in place, so
    the delta never reads a Message neither state holds. A state that holds
    them all and one that holds some plan the same records.
    """

    before = previous.communication
    after = resulting.communication
    if before.messages is after.messages and (
        before.message_count == after.message_count
    ):
        return None
    if after.message_count < before.message_count:
        raise ValueError("A commit cannot remove Messages")
    if (before.held is None) != (after.held is None):
        raise ValueError("A commit cannot change how its state holds Messages")
    if before.held is None:
        same = identical_prefix_length(before.messages, after.messages)
        earlier = dict(_by_order(before, same))
        later = _by_order(after, same)
    else:
        earlier = dict(_by_order(before))
        later = _by_order(after)
    partition = CONTEXT_COMMUNICATION_MESSAGE.partition
    upserts = tuple(
        ActorStateRecordValue.capture(
            partition=partition,
            record_key=actor_state_record_key(str(message.message_id)),
            ordinal=order,
            payload=message,
        )
        for order, message in later
        if order >= before.message_count
        or (
            (stored := earlier.get(order)) is not None
            and stored is not message
            and stored != message
        )
    )
    if not upserts and after.message_count == before.message_count:
        return None
    return ActorStatePartitionDelta(
        partition=partition, record_count=after.message_count, upserts=upserts
    )


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (CONTEXT_COMMUNICATION_MESSAGE,)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_COMMUNICATION_MESSAGE.partition,
        # A whole read, such as an initial plan, needs every Message; a
        # commit plans the records it wrote from the Messages it holds.
        read_segments=lambda state: (
            CONTEXT_COMMUNICATION_MESSAGE.segment(state.communication.all_messages()),
        ),
        plan_delta=_message_delta,
    ),
)
