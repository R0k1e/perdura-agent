"""The Messages the Context posted or received."""

from __future__ import annotations

from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_COMMUNICATION_MESSAGE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_MESSAGE,
    PostedCommunicationMessage,
    lambda item: actor_state_record_key(str(item.message_id)),
    retired="context.communication_message",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (CONTEXT_COMMUNICATION_MESSAGE,)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_COMMUNICATION_MESSAGE.partition,
        # A current view holds some Messages; only the complete state
        # plans their records, so none is dropped or renumbered.
        read_segments=lambda state: (
            CONTEXT_COMMUNICATION_MESSAGE.segment(state.communication.all_messages()),
        ),
    ),
)
