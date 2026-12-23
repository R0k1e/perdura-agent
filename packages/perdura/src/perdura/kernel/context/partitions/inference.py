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
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_INFERENCE_ADMISSION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE_ADMISSION,
    InferenceAdmission,
    lambda item: actor_state_record_key(str(item.origin.operation_id)),
)

CONTEXT_INFERENCE_NOTE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE_NOTE,
    InferenceNote,
    lambda item: actor_state_record_key(str(item.inference_id)),
)

CONTEXT_INFERENCE_TURN = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE_TURN,
    InferenceTurnRecord,
    lambda item: actor_state_record_key(str(item.message_id)),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_INFERENCE_ADMISSION,
    CONTEXT_INFERENCE_NOTE,
    CONTEXT_INFERENCE_TURN,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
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
