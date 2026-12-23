"""The Operations current state keeps."""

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

# The Operations of the current Steps, kept apart from the Operation history
# so a Context opens without reading that history.
CONTEXT_CURRENT_OPERATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_OPERATION,
    NativeOperationRecord,
    lambda item: actor_state_record_key(str(item.operation_id)),
    retired="context.current_operation",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (CONTEXT_CURRENT_OPERATION,)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CURRENT_OPERATION.partition,
        read_segments=lambda state: (
            CONTEXT_CURRENT_OPERATION.segment(state.current_operations.operations),
        ),
    ),
)
