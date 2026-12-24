"""The namespace generation head and its observation."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import NamespaceView
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

# At most one record: the generation the Context's namespace currently is.
CONTEXT_NAMESPACE_HEAD = keyed_partition_contract(
    ActorStatePartition.CONTEXT_NAMESPACE,
    NamespaceLineageEntry,
    lambda _item: actor_state_record_key("head"),
    kind="head",
    retired="context.namespace_head",
)

CONTEXT_NAMESPACE_VIEW = singleton_partition_contract(
    ActorStatePartition.CONTEXT_NAMESPACE,
    NamespaceView,
    kind="view",
    retired="context.namespace_view",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_NAMESPACE,
        (
            CONTEXT_NAMESPACE_HEAD,
            CONTEXT_NAMESPACE_VIEW,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_NAMESPACE_HEAD.partition,
        read_segments=lambda state: (
            CONTEXT_NAMESPACE_HEAD.segment(
                () if state.namespace_head is None else (state.namespace_head,)
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_NAMESPACE_VIEW.partition,
        read_segments=lambda state: (
            CONTEXT_NAMESPACE_VIEW.segment(
                ()
                if state.code_runs.namespace_view is None
                else (state.code_runs.namespace_view,)
            ),
        ),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_NAMESPACE,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
