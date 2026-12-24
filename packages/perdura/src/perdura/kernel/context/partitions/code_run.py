"""CodeRuns from submission to settlement."""

from __future__ import annotations

from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.state import ContextState, held_archived_code_runs
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_CODE_RUN_PENDING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN,
    CodeRunSubmission,
    lambda item: actor_state_record_key(str(item.code_run_id)),
    kind="pending",
    retired="context.code_run_pending",
)

CONTEXT_CODE_RUN_ACTIVE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN,
    CodeRunClaim,
    lambda item: actor_state_record_key(str(item.claim_id)),
    kind="active",
    retired="context.code_run_active",
)

CONTEXT_CODE_RUN_SETTLED = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN,
    CodeRunSettlement,
    lambda item: actor_state_record_key(str(item.claim.code_run_id)),
    kind="settled",
    retired="context.code_run_settled",
)

CONTEXT_CODE_RUN_RECORD = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN,
    CodeRunRecord,
    lambda item: actor_state_record_key(str(item.code_run_id)),
    kind="record",
    retired="context.code_run_record",
)

# What an Agent did in each CodeRun a released build ran as a Step. Only a
# read of history needs it; the upgrade of a released store writes it once.
CONTEXT_CODE_RUN_ARCHIVE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN,
    ArchivedCodeRun,
    lambda item: actor_state_record_key(str(item.code_run_id)),
    kind="archived",
    retired="context.code_run_archive",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_CODE_RUN,
        (
            CONTEXT_CODE_RUN_PENDING,
            CONTEXT_CODE_RUN_ACTIVE,
            CONTEXT_CODE_RUN_SETTLED,
            CONTEXT_CODE_RUN_RECORD,
            CONTEXT_CODE_RUN_ARCHIVE,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CODE_RUN_PENDING.partition,
        read_segments=lambda state: (
            CONTEXT_CODE_RUN_PENDING.segment(state.code_runs.pending),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CODE_RUN_ACTIVE.partition,
        read_segments=lambda state: (
            CONTEXT_CODE_RUN_ACTIVE.segment(state.code_runs.running),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CODE_RUN_SETTLED.partition,
        read_segments=lambda state: (
            CONTEXT_CODE_RUN_SETTLED.segment(state.code_runs.settled),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CODE_RUN_RECORD.partition,
        read_segments=lambda state: (
            CONTEXT_CODE_RUN_RECORD.segment(state.code_runs.records),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_CODE_RUN_ARCHIVE.partition,
        read_segments=lambda state: (
            CONTEXT_CODE_RUN_ARCHIVE.segment(held_archived_code_runs(state)),
        ),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_CODE_RUN,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
