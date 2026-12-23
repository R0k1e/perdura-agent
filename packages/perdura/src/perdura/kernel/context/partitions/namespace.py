"""The namespace generation head and its observation."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import NamespaceView
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

# At most one record: the generation the Context's namespace currently is.
CONTEXT_NAMESPACE_HEAD = keyed_partition_contract(
    ActorStatePartition.CONTEXT_NAMESPACE_HEAD,
    NamespaceLineageEntry,
    lambda _item: actor_state_record_key("head"),
)

CONTEXT_NAMESPACE_VIEW = singleton_partition_contract(
    ActorStatePartition.CONTEXT_NAMESPACE_VIEW, NamespaceView
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_NAMESPACE_HEAD,
    CONTEXT_NAMESPACE_VIEW,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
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
