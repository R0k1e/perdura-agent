"""Inputs waiting to be claimed, with their frames and deliveries."""

from __future__ import annotations

from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
)

CONTEXT_CONVERSATION_INPUT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CONVERSATION_INPUT,
    ContextConversationInput,
    lambda item: actor_state_record_key(str(item.message_id)),
)

CONTEXT_RUN_INBOX_FRAME = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN_INBOX_FRAME,
    RunInboxFrame,
    lambda item: actor_state_record_key(str(item.message_id)),
)

CONTEXT_RUN_INBOX_DELIVERY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY,
    RunInboxDelivery,
    lambda item: actor_state_record_key(str(item.run_id), str(item.message_id)),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_CONVERSATION_INPUT,
    CONTEXT_RUN_INBOX_FRAME,
    CONTEXT_RUN_INBOX_DELIVERY,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CONVERSATION_INPUT.partition,
        read_segments=lambda state: (
            CONTEXT_CONVERSATION_INPUT.segment(state.conversation_inputs),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RUN_INBOX_FRAME.partition,
        read_segments=lambda state: (
            CONTEXT_RUN_INBOX_FRAME.segment(state.inbox.frames),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RUN_INBOX_DELIVERY.partition,
        read_segments=lambda state: (
            CONTEXT_RUN_INBOX_DELIVERY.segment(state.inbox.deliveries),
        ),
    ),
)
