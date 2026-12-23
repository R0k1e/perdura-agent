"""The committed result bodies a Context's history names."""

from __future__ import annotations

from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.kernel.operation.result_storage import HistoryBlob

CONTEXT_HISTORY_BLOB = keyed_partition_contract(
    ActorStatePartition.CONTEXT_HISTORY_BLOB,
    HistoryBlob,
    lambda item: actor_state_record_key(str(item.sha256)),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (CONTEXT_HISTORY_BLOB,)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_HISTORY_BLOB.partition,
        read_segments=lambda state: (
            CONTEXT_HISTORY_BLOB.segment(state.history_blobs),
        ),
    ),
)
