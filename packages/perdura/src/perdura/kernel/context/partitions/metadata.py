"""The Context record, its reclaim archive flag and its instructions revision."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import CodeGoalRevision
from perdura.kernel.context.current_state_records import ContextReclaimArchive
from perdura.kernel.context.models import (
    ContextMetadata,
    ContextRecord,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_METADATA = singleton_partition_contract(
    ActorStatePartition.CONTEXT_METADATA, ContextMetadata
)

CONTEXT_RECLAIM_ARCHIVE = singleton_partition_contract(
    ActorStatePartition.CONTEXT_RECLAIM_ARCHIVE, ContextReclaimArchive
)

CONTEXT_CODE_GOAL_REVISION = singleton_partition_contract(
    ActorStatePartition.CONTEXT_CODE_GOAL_REVISION, CodeGoalRevision
)


def _metadata(record: ContextRecord) -> ContextMetadata:
    return ContextMetadata.model_validate(
        record.model_dump(mode="python", exclude={"declarations"})
    )


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_METADATA,
    CONTEXT_RECLAIM_ARCHIVE,
    CONTEXT_CODE_GOAL_REVISION,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_METADATA.partition,
        read_segments=lambda state: (
            CONTEXT_METADATA.singleton_segment(state.record, _metadata),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RECLAIM_ARCHIVE.partition,
        read_segments=lambda state: (
            CONTEXT_RECLAIM_ARCHIVE.segment(
                (ContextReclaimArchive(),) if state.reclaimed_close_archived else ()
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CODE_GOAL_REVISION.partition,
        read_segments=lambda state: (
            CONTEXT_CODE_GOAL_REVISION.segment(
                (state.code_runs.goal_revision,)
                if state.code_runs.uses_stored_goal_revision
                else (),
            ),
        ),
    ),
)
