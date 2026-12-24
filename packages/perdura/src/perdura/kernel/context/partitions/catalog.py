"""Every native Context current-state partition: one contract and one projection."""

from __future__ import annotations

from perdura.kernel.context.partitions import (
    channel,
    code_run,
    configuration,
    declaration,
    delivery,
    inbox,
    inference,
    legacy_execution,
    message,
    metadata,
    namespace,
    operation,
    operation_history,
    resource,
    section,
    subscription,
    value,
    work,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
)
from perdura.kernel.messaging.actor_state_partitions import CONTEXT_STATE_PARTITIONS
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

_OBJECTS = (
    metadata,
    declaration,
    section,
    namespace,
    channel,
    message,
    delivery,
    inbox,
    inference,
    code_run,
    operation,
    operation_history,
    work,
    subscription,
    resource,
    value,
    configuration,
    legacy_execution,
)

CONTEXT_PARTITION_CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = tuple(
    sorted(
        (contract for module in _OBJECTS for contract in module.CONTRACTS),
        key=lambda contract: contract.partition.value,
    )
)
if (
    tuple(contract.partition for contract in CONTEXT_PARTITION_CONTRACTS)
    != CONTEXT_STATE_PARTITIONS
):
    raise ValueError("Every Context partition requires exactly one contract")

CONTEXT_PARTITION_PROJECTIONS: tuple[
    ActorStatePartitionProjection[ContextState], ...
] = tuple(
    sorted(
        (projection for module in _OBJECTS for projection in module.PROJECTIONS),
        key=lambda projection: projection.partition.value,
    )
)
if (
    tuple(projection.partition for projection in CONTEXT_PARTITION_PROJECTIONS)
    != CONTEXT_STATE_PARTITIONS
):
    raise ValueError("Every Context partition requires one current-state projection")
