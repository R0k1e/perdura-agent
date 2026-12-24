"""The five context sections."""

from __future__ import annotations

from perdura.kernel.context.context_sections import (
    ContextSections,
    ContextSectionsHead,
    StoredContextEntry,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_SECTIONS_HEAD = singleton_partition_contract(
    ActorStatePartition.CONTEXT_SECTION,
    ContextSectionsHead,
    kind="head",
    retired="context.sections_head",
)

CONTEXT_SECTION_ENTRY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SECTION,
    StoredContextEntry,
    lambda item: actor_state_record_key(item.entry.id),
    kind="entry",
    retired="context.section_entry",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_SECTION,
        (
            CONTEXT_SECTIONS_HEAD,
            CONTEXT_SECTION_ENTRY,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_SECTIONS_HEAD.partition,
        read_segments=lambda state: (
            CONTEXT_SECTIONS_HEAD.segment(
                ()
                if state.context_sections == ContextSections()
                else (state.context_sections.head,)
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_SECTION_ENTRY.partition,
        read_segments=lambda state: (
            CONTEXT_SECTION_ENTRY.segment(state.context_sections.stored_entries()),
        ),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_SECTION,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
