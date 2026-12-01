"""The live executor consumes the exact committed native Run and attempt."""

import pytest
from helpers.agent_context import empty_agent_data_plane
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import python_value_ref
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDefinition,
    AgentPromptWindowPolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.committed_step_executor import (
    build_committed_step_executor,
)
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepCompletedExit,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.step_namespace_generations import (
    WithdrawnStepNamespaceGenerations,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)


@pytest.mark.anyio
async def test_executor_refuses_foreign_context_and_attempt_before_running():
    context_id = ContextId("owner")
    run_id = RunId("invocation")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Owner",
                goal="Goal",
            ),
        )
    )
    invocation = RunInvocation(
        context_id=context_id,
        run_id=run_id,
        operation_id=OperationId("invoke"),
    )
    admitted = admit_run(
        state,
        invocation,
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    run = admitted.run(run_id)
    directive = ExecuteCommittedStep(
        goal_signature=state.record.goal_signature,
        run=run,
        attempt=AttemptOrdinal(2),
        step_id=StepId("step"),
        step_index=StepSeq(0),
        step_started_message_id=MessageId("started"),
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Read",)),
            data_plane=empty_agent_data_plane(),
            visible_messages=(),
        ),
        settings=run.configuration.settings,
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=8,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        occurred_at=OccurredAt(1),
    )
    calls = []
    closed = []

    class Runtime:
        async def run(self, execution, **kwargs):
            calls.append(execution)
            return StepExecutionReport(
                exit=StepCompletedExit(
                    kind=StepExitKind.COMPLETED,
                    output=StepOutput(value=python_value_ref("answer")),
                ),
                transition=RunContinue(),
            )

        async def dump_namespace(self):
            raise AssertionError("Withdrawn namespace cannot be dumped")

        async def restore_namespace(
            self, payload, source_step_terminal_message_id, **_recovery_inputs
        ):
            raise AssertionError("Withdrawn namespace cannot be restored")

        async def close(self):
            closed.append(True)

    executor = build_committed_step_executor(
        context_id=context_id,
        run_id=run_id,
        attempt=AttemptOrdinal(2),
        runtime=Runtime(),
        generations=WithdrawnStepNamespaceGenerations(),
    )

    async def execute(value):
        return await executor.execute(
            value,
            execution_deadline=create_local_deadline(5),
        )

    foreign = run.model_copy(
        update={
            "invocation": invocation.model_copy(
                update={"context_id": ContextId("other")}
            )
        }
    )
    with pytest.raises(ValueError, match="identity mismatch"):
        await execute(directive.model_copy(update={"run": foreign}))
    with pytest.raises(ValueError, match="stale or foreign attempt"):
        await execute(directive.model_copy(update={"attempt": AttemptOrdinal(3)}))
    assert (await execute(directive)).transition == RunContinue()
    assert calls[0].run == run
    await executor.close()
    await executor.close()
    assert closed == [True]
