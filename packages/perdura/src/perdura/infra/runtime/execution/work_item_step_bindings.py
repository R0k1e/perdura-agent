"""Host proposal of Step WorkItem bindings from kernel WorkState."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.syscall import OperationState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.projection import (
    project_work_item_handle_data,
)
from perdura.kernel.context.work_ref_locations import (
    WorkRefLocation,
    work_ref_locations,
)
from perdura.kernel.execution.runtime_context import StepRuntimeWorkItemBinding
from perdura.kernel.execution.work_item_public_name import (
    WORK_ITEM_HANDLE_TYPE,
    mint_work_item_public_name,
)
from perdura.primitive.identities import MessageId, RunId

_HOST_RESERVED_PUBLIC_NAMES = frozenset({"me"})


def work_item_bindings_for_run(
    state: ContextState,
    *,
    run_id: RunId,
    user_timezone: str | None,
) -> tuple[StepRuntimeWorkItemBinding, ...]:
    """Bind the actual Context plan and locate citations in this Run history."""

    run = state.run(run_id)
    taken = set(_HOST_RESERVED_PUBLIC_NAMES)
    bindings: list[StepRuntimeWorkItemBinding] = []
    for item in state.work.open_items(run.invocation.context_id):
        public_name = mint_work_item_public_name(item.goal, taken)
        taken.add(public_name)
        ref_ids = tuple(
            ref.message_id for ref in item.refs if ref.message_id is not None
        )
        locations: Mapping[MessageId, WorkRefLocation] = work_ref_locations(
            state,
            ref_ids,
        )
        operations: OperationState | None = state.operations
        bindings.append(
            StepRuntimeWorkItemBinding(
                public_name=public_name,
                handle_type=WORK_ITEM_HANDLE_TYPE,
                data=project_work_item_handle_data(
                    state.work,
                    item.work_item_id,
                    user_timezone=user_timezone,
                    ref_locations=locations,
                    operations=operations,
                    results=state.results,
                ),
            )
        )
    return tuple(bindings)
