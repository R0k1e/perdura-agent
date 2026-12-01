"""A Task whose Steps share no interpreter builds and discards one per Step.

The contract is that no value, function or Handle survives from one Step to
the next, and the way this implementation keeps it is the strongest one
available: the Step's whole execution residency is created for that Step and
closed with it, so there is no namespace left over to survive (NAMESPACE-001).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.agent_context import empty_agent_data_plane
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import python_value_ref
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDefinition,
    AgentPromptWindowPolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.runtime.execution.fresh_per_step_execution import (
    FreshPerStepLiveExecution,
    FreshPerStepLiveExecutionFactory,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    build_context_filesystem_projection,
)
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import RunActivation, StepExecutionReport
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepCompletedExit,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.namespace_generation import NamespacePayloadChecksum
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import RunContinue, RunTransitionKind
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)


@dataclass
class _Residency:
    """One built runtime, which records that it ran and that it was closed."""

    label: int
    runs: list[StepSeq] = field(default_factory=list)
    closed: bool = False

    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del execution_deadline
        self.runs.append(execution.step_index)
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(kind=RunTransitionKind.CONTINUE),
        )

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        raise AssertionError("this scenario dumps no namespace")

    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None:
        del expected_step_terminal_message_id, environment_replaced
        raise AssertionError("this scenario restores no namespace")

    async def close(self) -> None:
        self.closed = True


@dataclass
class _FailingResidency(_Residency):
    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del execution, execution_deadline
        raise RuntimeError("the sandbox died mid-Step")


class _Residencies:
    def __init__(self, kind: type[_Residency] = _Residency) -> None:
        self.built: list[_Residency] = []
        self._kind = kind

    def __call__(self) -> _Residency:
        residency = self._kind(label=len(self.built))
        self.built.append(residency)
        return residency


def _run_state() -> ContextState:
    context_id, run_id = ContextId("context-1"), RunId("run-1")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Fresh",
                goal="",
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
    return state


def _run_record() -> RunRecord:
    return _run_state().run(RunId("run-1"))


def _execution(step_index: int) -> CommittedStepExecution:
    return CommittedStepExecution(
        goal_signature=ContextGoalSignature(),
        run=_run_record(),
        attempt=AttemptOrdinal(1),
        step_id=StepId(f"step-{step_index}"),
        step_index=StepSeq(step_index),
        step_started_message_id=MessageId(f"step-started-{step_index}"),
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Do the task.",)),
            data_plane=empty_agent_data_plane(),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id="model-1"),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=8,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        occurred_at=OccurredAt(10.0),
    )


async def _run(execution_runtime: FreshPerStepLiveExecution, step_index: int) -> None:
    await execution_runtime.run(
        _execution(step_index),
        execution_deadline=create_local_deadline(60.0),
    )


@pytest.mark.anyio
async def test_each_step_runs_in_a_residency_built_for_it_and_closed_with_it() -> None:
    residencies = _Residencies()
    runtime = FreshPerStepLiveExecution(residencies)

    await _run(runtime, 0)
    await _run(runtime, 1)
    await _run(runtime, 2)

    assert [residency.runs for residency in residencies.built] == [
        [StepSeq(0)],
        [StepSeq(1)],
        [StepSeq(2)],
    ]
    assert all(residency.closed for residency in residencies.built)


@pytest.mark.anyio
async def test_a_step_that_raises_still_discards_its_residency() -> None:
    residencies = _Residencies(_FailingResidency)
    runtime = FreshPerStepLiveExecution(residencies)

    with pytest.raises(RuntimeError, match="sandbox died"):
        await _run(runtime, 0)

    assert len(residencies.built) == 1
    assert residencies.built[0].closed


@pytest.mark.anyio
async def test_nothing_asks_this_runtime_for_a_namespace() -> None:
    """Both halves of the withdrawal are selected together, or neither is.

    The generation collaborator this residency is paired with asks for no dump
    and no restore. If it were ever paired with the publishing one, that would
    be a composition defect, and these refusals name it rather than handing
    back an empty namespace the executor would then publish.
    """

    runtime = FreshPerStepLiveExecution(_Residencies())

    with pytest.raises(RuntimeError, match="shares no interpreter"):
        await runtime.dump_namespace()
    with pytest.raises(RuntimeError, match="shares no interpreter"):
        await runtime.restore_namespace(
            b"payload",
            MessageId("terminal"),
            expected_step_terminal_message_id=MessageId("terminal"),
            environment_replaced=False,
        )


@pytest.mark.anyio
async def test_closing_the_task_runtime_closes_no_residency_twice() -> None:
    residencies = _Residencies()
    runtime = FreshPerStepLiveExecution(residencies)
    await _run(runtime, 0)

    await runtime.close()

    assert [residency.closed for residency in residencies.built] == [True]


@pytest.mark.anyio
async def test_the_factory_defers_every_residency_to_the_step_that_needs_one(
    tmp_path: Path,
) -> None:
    """Binding a Task builds no interpreter; running a Step builds exactly one.

    A residency built at activation would be shared by the Task's Steps, which
    is the behaviour this configuration withdraws.
    """

    built: list[RunId] = []

    def inner(
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> _Residency:
        del instance_root
        built.append(activation.run.invocation.run_id)
        return _Residency(label=len(built))

    runtime = FreshPerStepLiveExecutionFactory(inner)(
        instance_root=tmp_path,
        filesystem=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=_run_record().invocation.context_id,
            context_id=_run_record().invocation.context_id,
            run_id=_run_record().invocation.run_id,
            roots=context_filesystem_roots(
                tmp_path, _run_record().invocation.context_id
            ),
            user_root=(
                context_filesystem_roots(tmp_path, _run_record().invocation.context_id)
            ).workspace,
        ),
        activation=RunActivation(
            file_policy=CurrentFilePolicy(
                instance_id=InstanceId("fresh-runtime-fixture"),
                context_id=_run_state().record.context_id,
                goal_epoch=_run_state().record.permission_goal_epoch,
                lineage=ContextLineage(nodes=(_run_state().record,)),
            ),
            goal_signature=ContextGoalSignature(),
            run=_run_record(),
            attempt=AttemptOrdinal(1),
            settings=ExecutionSettings(default_model_id="model-1"),
        ),
    )
    assert built == []

    await _run(runtime, 0)
    await _run(runtime, 1)

    assert built == [RunId("run-1"), RunId("run-1")]
