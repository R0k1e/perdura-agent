"""The communication structure: endpoints, Channels, members and read cursors."""

from __future__ import annotations

from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    EndpointProjection,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_COMMUNICATION_ENDPOINT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_ENDPOINT,
    EndpointProjection,
    lambda item: actor_state_record_key(str(item.endpoint.endpoint_id)),
)

CONTEXT_COMMUNICATION_CHANNEL = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_CHANNEL,
    ChannelProjection,
    lambda item: actor_state_record_key(str(item.definition.channel_id)),
)

CONTEXT_COMMUNICATION_MEMBERSHIP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_MEMBERSHIP,
    ChannelMembership,
    lambda item: actor_state_record_key(str(item.channel_id), str(item.endpoint_id)),
)

CONTEXT_COMMUNICATION_READ_CURSOR = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_READ_CURSOR,
    ChannelReadCursor,
    lambda item: actor_state_record_key(
        str(item.channel_id), str(item.reader_endpoint_id)
    ),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_COMMUNICATION_ENDPOINT,
    CONTEXT_COMMUNICATION_CHANNEL,
    CONTEXT_COMMUNICATION_MEMBERSHIP,
    CONTEXT_COMMUNICATION_READ_CURSOR,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_COMMUNICATION_ENDPOINT.partition,
        read_segments=lambda state: (
            CONTEXT_COMMUNICATION_ENDPOINT.segment(state.communication.endpoints),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_COMMUNICATION_CHANNEL.partition,
        read_segments=lambda state: (
            CONTEXT_COMMUNICATION_CHANNEL.segment(state.communication.channels),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_COMMUNICATION_MEMBERSHIP.partition,
        read_segments=lambda state: (
            CONTEXT_COMMUNICATION_MEMBERSHIP.segment(state.communication.memberships),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_COMMUNICATION_READ_CURSOR.partition,
        read_segments=lambda state: (
            CONTEXT_COMMUNICATION_READ_CURSOR.segment(
                state.communication.channel_read_cursors
            ),
        ),
    ),
)
