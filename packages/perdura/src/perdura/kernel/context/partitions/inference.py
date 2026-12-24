"""Inference admissions, notes and turns."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferenceNote,
    InferenceTurnRecord,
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

CONTEXT_INFERENCE_ADMISSION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE,
    InferenceAdmission,
    lambda item: actor_state_record_key(str(item.origin.operation_id)),
    kind="admission",
    retired="context.inference_admission",
)

CONTEXT_INFERENCE_NOTE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE,
    InferenceNote,
    lambda item: actor_state_record_key(str(item.inference_id)),
    kind="note",
    retired="context.inference_note",
)

CONTEXT_INFERENCE_TURN = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE,
    InferenceTurnRecord,
    lambda item: actor_state_record_key(str(item.message_id)),
    kind="turn",
    retired="context.inference_turn",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_INFERENCE,
        (
            CONTEXT_INFERENCE_ADMISSION,
            CONTEXT_INFERENCE_NOTE,
            CONTEXT_INFERENCE_TURN,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_INFERENCE_ADMISSION.partition,
        read_segments=lambda state: (
            CONTEXT_INFERENCE_ADMISSION.segment(state.code_runs.admissions),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_INFERENCE_NOTE.partition,
        read_segments=lambda state: (
            CONTEXT_INFERENCE_NOTE.segment(state.code_runs.notes),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_INFERENCE_TURN.partition,
        read_segments=lambda state: (
            CONTEXT_INFERENCE_TURN.segment(state.code_runs.turns),
        ),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_INFERENCE,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
