"""Resources, exports, references and grounded write versions."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.context_reference import ReferenceRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.kernel.resource.models import (
    ResourceExportHead,
    ResourceRecord,
)
from perdura.primitive.json import canonical_json

CONTEXT_RESOURCE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RESOURCE,
    ResourceRecord,
    lambda item: actor_state_record_key(str(item.resource_id)),
)

CONTEXT_RESOURCE_EXPORT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RESOURCE_EXPORT,
    ResourceExportHead,
    lambda item: actor_state_record_key(str(item.export_id)),
)

CONTEXT_REFERENCE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_REFERENCE,
    ReferenceRecord,
    lambda item: actor_state_record_key(str(item.reference_id)),
)

CONTEXT_GROUNDED_WRITE_VERSION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_GROUNDED_WRITE_VERSION,
    GroundedWriteVersion,
    lambda item: actor_state_record_key(
        sha256(canonical_json([item.path, item.sha256]).encode("utf-8")).hexdigest()
    ),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_RESOURCE,
    CONTEXT_RESOURCE_EXPORT,
    CONTEXT_REFERENCE,
    CONTEXT_GROUNDED_WRITE_VERSION,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RESOURCE.partition,
        read_segments=lambda state: (
            CONTEXT_RESOURCE.segment(state.resources.records),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RESOURCE_EXPORT.partition,
        read_segments=lambda state: (
            CONTEXT_RESOURCE_EXPORT.segment(state.resources.export_heads),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_REFERENCE.partition,
        read_segments=lambda state: (CONTEXT_REFERENCE.segment(state.references),),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_GROUNDED_WRITE_VERSION.partition,
        read_segments=lambda state: (
            CONTEXT_GROUNDED_WRITE_VERSION.segment(state.grounded_write_versions),
        ),
    ),
)
