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
    KindedPartitionDeclaration,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_METADATA = singleton_partition_contract(
    ActorStatePartition.CONTEXT_METADATA,
    ContextMetadata,
    kind="record",
    retired="context.metadata",
)

CONTEXT_RECLAIM_ARCHIVE = singleton_partition_contract(
    ActorStatePartition.CONTEXT_METADATA,
    ContextReclaimArchive,
    kind="reclaim_archive",
    retired="context.reclaim_archive",
)

CONTEXT_CODE_GOAL_REVISION = singleton_partition_contract(
    ActorStatePartition.CONTEXT_METADATA,
    CodeGoalRevision,
    kind="goal_revision",
    retired="context.code_goal_revision",
)


def _metadata(record: ContextRecord) -> ContextMetadata:
    return ContextMetadata.model_validate(
        record.model_dump(mode="python", exclude={"declarations"})
    )


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_METADATA,
        (
            CONTEXT_METADATA,
            CONTEXT_RECLAIM_ARCHIVE,
            CONTEXT_CODE_GOAL_REVISION,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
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
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_METADATA,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
