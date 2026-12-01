"""First reachability stays in the exit and the associated Agent report."""

from helpers.compound_context_facts import observations
from helpers.declared_waker_fixtures import (
    RUN_ID,
    execution_record,
    exit_command,
    project_context_batch,
    recorded_step_batch,
    state_with_active_step,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.execution.step_report import STEP_REPORT, StepReport
from perdura.kernel.run.commands import RunContinue


def test_nested_handle_reachability_reaches_the_agent_once() -> None:
    state = state_with_active_step()
    execution = execution_record().model_copy(
        update={
            "namespace_observation": StepNamespaceObservation(
                variables=(), functions=(), handles=(), variable_memory_total_bytes=0
            )
        }
    )
    command = exit_command(transition=RunContinue(), execution=execution).model_copy(
        update={"namespace_handle_types": ("ShellInvocationHandle",)}
    )
    batch = recorded_step_batch(command, state)
    projected = project_context_batch(state, batch)
    assert projected.run(RUN_ID).observed_handle_types == ("ShellInvocationHandle",)
    report = next(
        message for message in observations(batch) if message.meta.name == STEP_REPORT
    )
    assert isinstance(report.data, StepReport)
    assert (
        report.data.handles_now_reachable == projected.run(RUN_ID).observed_handle_types
    )
    assert tuple(row.message_id for row in projected.inbox.pending(RUN_ID)) == (
        report.meta.id,
    )
