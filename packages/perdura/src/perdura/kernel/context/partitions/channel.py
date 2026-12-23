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
    KindedPartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_COMMUNICATION_ENDPOINT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CHANNEL,
    EndpointProjection,
    lambda item: actor_state_record_key(str(item.endpoint.endpoint_id)),
    kind="endpoint",
    retired="context.communication_endpoint",
)

CONTEXT_COMMUNICATION_CHANNEL = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CHANNEL,
    ChannelProjection,
    lambda item: actor_state_record_key(str(item.definition.channel_id)),
    kind="channel",
    retired="context.communication_channel",
)

CONTEXT_COMMUNICATION_MEMBERSHIP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CHANNEL,
    ChannelMembership,
    lambda item: actor_state_record_key(str(item.channel_id), str(item.endpoint_id)),
    kind="membership",
    retired="context.communication_membership",
)

CONTEXT_COMMUNICATION_READ_CURSOR = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CHANNEL,
    ChannelReadCursor,
    lambda item: actor_state_record_key(
        str(item.channel_id), str(item.reader_endpoint_id)
    ),
    kind="read_cursor",
    retired="context.communication_read_cursor",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_CHANNEL,
        (
            CONTEXT_COMMUNICATION_ENDPOINT,
            CONTEXT_COMMUNICATION_CHANNEL,
            CONTEXT_COMMUNICATION_MEMBERSHIP,
            CONTEXT_COMMUNICATION_READ_CURSOR,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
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
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_CHANNEL,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
