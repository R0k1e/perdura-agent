"""Inputs waiting to be claimed, with their frames and deliveries."""

from __future__ import annotations

from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
)

CONTEXT_CONVERSATION_INPUT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INBOX,
    ContextConversationInput,
    lambda item: actor_state_record_key(str(item.message_id)),
    kind="input",
    retired="context.conversation_input",
)

CONTEXT_RUN_INBOX_FRAME = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INBOX,
    RunInboxFrame,
    lambda item: actor_state_record_key(str(item.message_id)),
    kind="frame",
    retired="context.run_inbox_frame",
)

CONTEXT_RUN_INBOX_DELIVERY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INBOX,
    RunInboxDelivery,
    lambda item: actor_state_record_key(str(item.run_id), str(item.message_id)),
    kind="delivery",
    retired="context.run_inbox_delivery",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_INBOX,
        (
            CONTEXT_CONVERSATION_INPUT,
            CONTEXT_RUN_INBOX_FRAME,
            CONTEXT_RUN_INBOX_DELIVERY,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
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
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_INBOX,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
