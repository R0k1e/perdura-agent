"""External deliveries and their circuit breakers."""

from __future__ import annotations

from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import CircuitBreakerRecord, DeliveryRecord
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_DELIVERY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_DELIVERY,
    DeliveryRecord,
    lambda item: actor_state_record_key(str(item.delivery_id)),
)

CONTEXT_DELIVERY_CIRCUIT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_DELIVERY_CIRCUIT,
    CircuitBreakerRecord,
    lambda item: actor_state_record_key(str(item.provider)),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_DELIVERY,
    CONTEXT_DELIVERY_CIRCUIT,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_DELIVERY.partition,
        read_segments=lambda state: (
            CONTEXT_DELIVERY.segment(state.delivery.deliveries),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_DELIVERY_CIRCUIT.partition,
        read_segments=lambda state: (
            CONTEXT_DELIVERY_CIRCUIT.segment(state.delivery.circuit_breakers),
        ),
    ),
)
