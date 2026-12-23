"""CodeRuns from submission to settlement."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.state import ContextState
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


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_CODE_RUN,
        (
            CONTEXT_CODE_RUN_PENDING,
            CONTEXT_CODE_RUN_ACTIVE,
            CONTEXT_CODE_RUN_SETTLED,
            CONTEXT_CODE_RUN_RECORD,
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
