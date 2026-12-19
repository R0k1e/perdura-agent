"""Step Work handles describe the Context plan without implicit greeting work."""

from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.execution.work_item_step_bindings import (
    work_item_bindings_for_run,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import ContextId, OperationId, RunId, WorkItemId


def test_only_nonterminal_explicit_plan_items_are_bound() -> None:
    context_id, run_id = ContextId("context"), RunId("run")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Plan",
                instructions="",
            ),
        )
    )
    state = admit_run(
        state,
        RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("admit"),
        ),
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    assert work_item_bindings_for_run(state, run_id=run_id, user_timezone=None) == ()
    work = WorkState(
        items=(
            WorkItemRecord(
                work_item_id=WorkItemId("read"),
                context_id=context_id,
                goal="Read source",
            ),
            WorkItemRecord(
                work_item_id=WorkItemId("done"),
                context_id=context_id,
                goal="Completed",
                phase=WorkPhase.COMPLETED,
            ),
        )
    )
    bound = work_item_bindings_for_run(
        state.model_copy(update={"work": work}), run_id=run_id, user_timezone=None
    )
    assert [(item.public_name, item.data["work_item_id"]) for item in bound] == [
        ("read_source", "read")
    ]
