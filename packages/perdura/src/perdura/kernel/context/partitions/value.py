"""The Context value index: every committed body of its content-addressed store."""

from __future__ import annotations

from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_index import ContextValue, value_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    adapted_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from pydantic import TypeAdapter

# Stored in the partition that held result bodies alone until the Context
# partitions are merged.
CONTEXT_VALUE = adapted_partition_contract(
    ActorStatePartition.CONTEXT_VALUE,
    ContextValue,
    TypeAdapter(ContextValue),
    value_record_key,
    retired="context.history_blob",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (CONTEXT_VALUE,)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_VALUE.partition,
        read_segments=lambda state: (CONTEXT_VALUE.segment(state.value_index.entries),),
    ),
)
