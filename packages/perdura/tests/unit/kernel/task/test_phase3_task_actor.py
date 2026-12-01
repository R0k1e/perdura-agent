from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.agent_context import empty_agent_data_plane
from helpers.context_execution import responsible_descriptor
from helpers.native_active_run import native_active_run
from helpers.native_external_runs import native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDefinition,
    AgentPromptWindowPolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.run_step_report import run_step_exit_command
from perdura.kernel.actor.ref import ActorClosedError
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.work.commands import CREATE_WORK, START_WORK
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    StartWorkItem,
    WorkItemOrigin,
)
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.execution_identity import derive_run_idle_message_id
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    StepCompletedExit,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.commands import (
    CancelRun,
    RecordStepExit,
    RunContinue,
    RunReturn,
    RunTransitionKind,
    RunWait,
)
from perdura.kernel.run.definitions import CANCEL_RUN, RECORD_STEP_EXIT
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)

from packages.perdura.tests.helpers.actor_deadline import (
    actor_test_deadline,
)


@dataclass
class _Executor:
    calls: list[ExecuteCommittedStep] = field(default_factory=list)
    close_calls: int = 0

    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        del execution_deadline
        self.calls.append(directive)
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def close(self) -> None:
        self.close_calls += 1


@dataclass
class _BlockingExecutor(_Executor):
    started: anyio.Event = field(default_factory=anyio.Event)
    release: anyio.Event = field(default_factory=anyio.Event)

    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        del execution_deadline
        self.calls.append(directive)
        self.started.set()
        await self.release.wait()
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )


@dataclass
class _WaitingExecutor(_Executor):
    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        del execution_deadline
        self.calls.append(directive)
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunWait(
                message_ids=(), reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED)
            ),
        )


@dataclass
class _FailingExecutor(_Executor):
    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        del execution_deadline
        self.calls.append(directive)
        raise RuntimeError("provider unavailable")


def _directive(run: RunRecord | None = None) -> ExecuteCommittedStep:
    return ExecuteCommittedStep(
        goal_signature=ContextGoalSignature(),
        run=_run() if run is None else run,
        attempt=AttemptOrdinal(1),
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        step_started_message_id=MessageId("step-started-1"),
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Do the task.",)),
            data_plane=empty_agent_data_plane(),
            visible_messages=(),
        ),
        settings=ExecutionSettings(),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=8,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        occurred_at=OccurredAt(4.0),
    )


def _run() -> RunRecord:
    owner = ContextId("actor-owner")
    record = ContextRecord(
        context_id=owner,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Actor",
        goal="Execute",
    )
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=owner,
            run_id=RunId("actor-run"),
            operation_id=OperationId("actor-operation"),
        ),
        responsible_endpoint_id=context_endpoint_id(owner),
        driver=responsible_descriptor(owner).driver,
        configuration=resolve_context(ContextLineage(nodes=(record,))),
        system_recovery_ceiling=3,
    )


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:actor"),
    )


async def _native_report(opened, owner, run_id, step_id, executor):
    state = await opened.contexts.snapshot(owner)
    step = state.step(step_id)
    directive = _directive(state.run(run_id)).model_copy(
        update={"step_id": step_id, "step_started_message_id": step.started_message_id}
    )
    async with PythonRuntimeActor.running(
        executor=executor, mailbox_capacity=2, clock=lambda: OccurredAt(5)
    ) as actor:
        report = await actor.ref.ask(directive, deadline=actor_test_deadline())
        return run_step_exit_command(
            step,
            report,
            occurred_at=actor.settled_at(step.started_message_id),
            source=_source(),
        )


@pytest.mark.anyio
async def test_waiting_step_checkpoint_anchors_the_step_terminal_not_task_transition(
    tmp_path: Path,
) -> None:
    async with native_active_run(tmp_path) as (opened, owner, run_id, step_id):
        command = await _native_report(
            opened, owner, run_id, step_id, _WaitingExecutor()
        )
        data = RecordStepExit.model_validate(command.data)
        receipt = await opened.commands.submit(
            owner, command, deadline=actor_test_deadline()
        )
        state = await opened.contexts.snapshot(owner)
        assert state.step(step_id).terminal_message_id == data.message_id
        assert receipt.message_ids.count(data.message_id) == 1
        assert data.occurred_at == OccurredAt(5)
        assert state.run(run_id).phase is RunPhase.WAITING
        located = await opened.contexts.get_message(
            owner, derive_run_idle_message_id(data.message_id)
        )
    assert located is not None
    position, _, idle = located
    assert position == receipt.last_position
    assert idle.meta.caused_by == data.message_id


class _LostReply:
    def __init__(self, contexts: ContextSupervisor) -> None:
        self.contexts = contexts
        self.commands: list[Command] = []
        self.receipts: list[AppendReceipt] = []

    async def current(self, context_id: ContextId):
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId):
        return await self.contexts.snapshot(context_id)

    def subscribe(self, context_id: ContextId):
        return self.contexts.subscribe(context_id)

    def artifacts_for(self, context_id: ContextId):
        return self.contexts.artifacts_for(context_id)

    async def read_command_receipt(self, context_id: ContextId, command_id: CommandId):
        return await self.contexts.read_command_receipt(context_id, command_id)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        receipt = await self.contexts.submit(context_id, command, deadline=deadline)
        if command.name == RECORD_STEP_EXIT:
            self.commands.append(command)
            self.receipts.append(receipt)
            if len(self.commands) == 1:
                raise TimeoutError("Committed Step reply lost")
        return receipt


class _ReturningExecutor(_Executor):
    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        report = await super().execute(directive, execution_deadline=execution_deadline)
        return report.model_copy(
            update={"transition": RunReturn(value=python_value_ref("step-output"))}
        )


@pytest.mark.anyio
async def test_parent_response_loss_reuses_command_without_rerunning_executor(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "lost-reply"},
            json={
                "goal": "Commit once",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                    "sandbox": "workspace-write",
                },
            },
        )
        assert response.status_code == 200, response.text
        owner = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(owner)
        admitted = await opened.contexts.snapshot(owner)
        (run,) = admitted.runs
        run_id = run.invocation.run_id
        proxy = _LostReply(opened.contexts)
        executor = _ReturningExecutor()
        completed = anyio.Event()

        def clock() -> OccurredAt:
            return OccurredAt(5)

        @asynccontextmanager
        async def factory(
            *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            async with PythonRuntimeActor.running(
                executor=executor, mailbox_capacity=2, clock=clock
            ) as actor:
                yield actor

        async def complete(run: RunRecord) -> None:
            completed.set()

        async with build_native_execution_supervisor(
            proxy, tmp_path, factory, complete, owner=owner, clock=lambda: OccurredAt(4)
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.wait()
        assert len(executor.calls) == 1
        assert len(proxy.commands) == 2
        assert proxy.commands[0] == proxy.commands[1]
        assert proxy.commands[0].model_dump(mode="json") == proxy.commands[
            1
        ].model_dump(mode="json")
        assert proxy.receipts[0] == proxy.receipts[1]
        assert RecordStepExit.model_validate(
            proxy.commands[0].data
        ).occurred_at == OccurredAt(5)
        state = await opened.contexts.snapshot(owner)
        assert state.run(run_id).phase is RunPhase.SUCCEEDED
        assert state.log_position == proxy.receipts[0].last_position


@pytest.mark.anyio
async def test_execution_failure_is_committed_by_the_python_runtime_actor() -> None:
    executor = _FailingExecutor()

    async with PythonRuntimeActor.running(
        executor=executor, mailbox_capacity=1, clock=lambda: OccurredAt(5.0)
    ) as actor:
        report = await actor.ref.ask(_directive(), deadline=actor_test_deadline())
        cached_report = await actor.ref.ask(
            _directive(), deadline=actor_test_deadline()
        )
        assert cached_report == report

    assert len(executor.calls) == 1
    assert report.exit.kind is StepExitKind.ERROR
    assert report.transition.kind is RunTransitionKind.FAIL
    assert "provider unavailable" in report.exit.error.developer.summary


@pytest.mark.anyio
async def test_receipt_accepts_state_derived_task_cancellation_message(
    tmp_path: Path,
) -> None:
    async with native_active_run(tmp_path) as (opened, owner, run_id, step_id):
        command = await _native_report(opened, owner, run_id, step_id, _Executor())
        await opened.commands.submit(
            owner,
            Command(
                command_id=CommandId("cancel-before-report"),
                name=CANCEL_RUN,
                data=CancelRun(
                    context_id=owner,
                    run_id=run_id,
                    mode=CancellationMode.GRACEFUL,
                    message_id=MessageId("cancel-before-report"),
                    occurred_at=OccurredAt(5),
                    source=_source(),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        receipt = await opened.commands.submit(
            owner, command, deadline=actor_test_deadline()
        )
        state = await opened.contexts.snapshot(owner)
        assert state.run(run_id).phase is RunPhase.CANCELLED
        assert receipt.message_ids == (state.step(step_id).terminal_message_id,)


@pytest.mark.anyio
async def test_receipt_accepts_a_job_suppressed_task_transition(tmp_path: Path) -> None:
    async with native_active_run(tmp_path) as (opened, owner, run_id, step_id):
        command = await _native_report(
            opened, owner, run_id, step_id, _WaitingExecutor()
        )
        for work_command in (
            Command(
                command_id=CommandId("work-create"),
                name=CREATE_WORK,
                data=CreateWorkItem(
                    context_id=owner,
                    work_item_id=WorkItemId("active-work"),
                    goal="Finish active work",
                    done_when=("Finished",),
                    origin=WorkItemOrigin.AGENT,
                    initial_refs=(),
                    message_id=MessageId("work-created"),
                    occurred_at=OccurredAt(4),
                ),
            ),
            Command(
                command_id=CommandId("work-start"),
                name=START_WORK,
                data=StartWorkItem(
                    work_item_id=WorkItemId("active-work"),
                    message_id=MessageId("work-started"),
                    occurred_at=OccurredAt(4),
                ),
            ),
        ):
            await opened.commands.submit(
                owner, work_command, deadline=actor_test_deadline()
            )
        data = RecordStepExit.model_validate(command.data)
        invalid_wait = data.model_copy(update={"transition": RunWait(message_ids=())})
        receipt = await opened.commands.submit(
            owner,
            command.model_copy(update={"data": invalid_wait}),
            deadline=actor_test_deadline(),
        )
        state = await opened.contexts.snapshot(owner)
        assert state.step(step_id).terminal is not None
        assert state.run(run_id).phase is RunPhase.RUNNING
        assert receipt.message_ids[0] == state.step(step_id).terminal_message_id


@pytest.mark.anyio
async def test_actor_has_bounded_mailbox_no_writer_surface_and_structured_close() -> (
    None
):
    executor = _Executor()

    with pytest.raises(ValueError, match="capacity"):
        PythonRuntimeActor(
            executor=executor, mailbox_capacity=0, clock=lambda: OccurredAt(5.0)
        )

    async with PythonRuntimeActor.running(
        executor=executor, mailbox_capacity=1, clock=lambda: OccurredAt(5.0)
    ) as actor:
        actor_ref = actor.ref
        assert actor.mailbox_capacity == 1
        assert not hasattr(actor, "message_log")
        assert not hasattr(actor, "repository")

    assert executor.close_calls == 1
    with pytest.raises(ActorClosedError):
        await actor_ref.ask(_directive(), deadline=actor_test_deadline())


@pytest.mark.anyio
async def test_shutdown_finishes_inflight_and_rejects_buffered_asks() -> None:
    executor = _BlockingExecutor()
    receipts: list[StepExecutionReport] = []
    errors: list[BaseException] = []

    async def ask(actor: PythonRuntimeActor) -> None:
        try:
            receipts.append(
                await actor.ref.ask(_directive(), deadline=actor_test_deadline())
            )
        except BaseException as error:
            errors.append(error)

    async def release_inflight_after_shutdown_begins() -> None:
        await anyio.sleep(0)
        executor.release.set()

    async with anyio.create_task_group() as task_group:
        async with PythonRuntimeActor.running(
            executor=executor, mailbox_capacity=1, clock=lambda: OccurredAt(5.0)
        ) as actor:
            task_group.start_soon(ask, actor)
            await executor.started.wait()
            task_group.start_soon(ask, actor)
            await anyio.sleep(0)
            task_group.start_soon(release_inflight_after_shutdown_begins)

    assert len(receipts) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], ActorClosedError)
    assert len(executor.calls) == 1
    assert executor.close_calls == 1


def test_directive_owns_one_complete_execution_input_contract() -> None:
    with pytest.raises(ValueError, match="ordered tuple"):
        ExecuteCommittedStep.model_validate(
            {
                **_directive().model_dump(mode="python"),
                "agent_context": {
                    "definition": {
                        "base_instructions": ("Do the task.",),
                    },
                    "visible_messages": [],
                },
            }
        )

    original = _directive()
    assert original.run.invocation.context_id == ContextId("actor-owner")
    assert original.run.invocation.run_id == RunId("actor-run")
    with pytest.raises(ValueError, match="compression"):
        ExecuteCommittedStep.model_validate(
            {**original.model_dump(mode="python"), "mode": "compression"}
        )
