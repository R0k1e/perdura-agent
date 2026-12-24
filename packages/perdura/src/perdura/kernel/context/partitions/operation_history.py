"""Every Operation, read only with the Context's history."""

from __future__ import annotations

from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.kernel.operation.records import NativeOperationRecord

CONTEXT_OPERATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_OPERATION_HISTORY,
    NativeOperationRecord,
    lambda item: actor_state_record_key(str(item.operation_id)),
    retired="context.operation",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (CONTEXT_OPERATION,)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_OPERATION.partition,
        read_segments=lambda state: (
            CONTEXT_OPERATION.segment(state.operations.operations),
        ),
    ),
)
