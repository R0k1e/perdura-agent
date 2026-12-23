"""WorkItems, the delegations the Context made, and result versions."""

from __future__ import annotations

from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import ResultStore
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_WORK_ITEM = keyed_partition_contract(
    ActorStatePartition.CONTEXT_WORK,
    WorkItemRecord,
    lambda item: actor_state_record_key(str(item.work_item_id)),
    kind="item",
    retired="context.work_item",
)

CONTEXT_DELEGATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_WORK,
    DelegationRecord,
    lambda item: actor_state_record_key(str(item.delegation_id)),
    kind="delegation",
    retired="context.delegation",
)

CONTEXT_RESULT_STORE = singleton_partition_contract(
    ActorStatePartition.CONTEXT_WORK,
    ResultStore,
    kind="result_store",
    retired="context.result_store",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_WORK,
        (
            CONTEXT_WORK_ITEM,
            CONTEXT_DELEGATION,
            CONTEXT_RESULT_STORE,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_WORK_ITEM.partition,
        read_segments=lambda state: (CONTEXT_WORK_ITEM.segment(state.work.items),),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_DELEGATION.partition,
        read_segments=lambda state: (CONTEXT_DELEGATION.segment(state.delegations),),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RESULT_STORE.partition,
        read_segments=lambda state: (CONTEXT_RESULT_STORE.segment((state.results,)),),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_WORK,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
