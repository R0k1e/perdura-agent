"""WorkItems, the delegations the Context made, and their result versions."""

from __future__ import annotations

from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.partitions.results import (
    publication_key,
    publication_segment,
    version_key,
    version_segment,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import (
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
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

# A WorkItem's result versions and publications, keyed under the WorkItem.
CONTEXT_RESULT_VERSION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_WORK,
    StoredResultVersion,
    version_key,
    kind="result_version",
    retired="context.work_result_version",
)

CONTEXT_RESULT_PUBLICATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_WORK,
    StoredResultPublication,
    publication_key,
    kind="result_publication",
    retired="context.work_result_publication",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_WORK,
        (
            CONTEXT_WORK_ITEM,
            CONTEXT_DELEGATION,
            CONTEXT_RESULT_VERSION,
            CONTEXT_RESULT_PUBLICATION,
        ),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_WORK,
        read_segments=lambda state: (
            CONTEXT_WORK_ITEM.segment(state.work.items),
            CONTEXT_DELEGATION.segment(state.delegations),
            version_segment(CONTEXT_RESULT_VERSION, state, with_work_item=True),
            publication_segment(CONTEXT_RESULT_PUBLICATION, state, with_work_item=True),
        ),
    ),
)
