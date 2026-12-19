from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands, context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    SOURCE,
    project_context_batch,
    state_with_active_step,
)
from helpers.python_values import encoded_python_value, python_value_ref
from helpers.recorded_prompt_histories import capture_definition
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
    AgentDataPlaneVariable,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelReasoningContinuity,
    ModelToolCall,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.abi.tool.handle_status import (
    HandleStates,
    ResultState,
    handle_state_summary,
)
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.recorded_step_decision import (
    RecordedStepInputFailed,
    RecordedStepInputResolver,
)
from perdura.infra.runtime.execution.live_step_execution import (
    PYTHON_VALUE_PREPARE_ERROR_LOCATION,
    LiveAgentStepExecution,
)
from perdura.infra.runtime.execution.step_decision_provider import (
    LiveStepInputProvider,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_segments import (
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionRequest,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepCompletedExit,
    StepErroredExit,
    StepExecutionRecord,
    StepExitKind,
    StepFailedExit,
    StepOutput,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespacePayloadChecksum,
    NamespaceRestorePayload,
    load_namespace,
)
from perdura.kernel.execution.namespace_state import (
    StepContextBinding,
    StepDashboardBinding,
    StepRuntimeContext,
    StepRuntimePreparation,
)
from perdura.kernel.execution.namespace_transport import encode_generation
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueUnavailable,
)
from perdura.kernel.execution.runtime_context import RecordedStepRuntimeContext
from perdura.kernel.execution.sandbox_errors import (
    EXEC_DEADLINE_STEP_ERROR_LOCATION,
    EXEC_DEADLINE_STEP_ERROR_SUMMARY,
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
    SANDBOX_DEATH_STEP_ERROR_SUMMARY,
    SandboxComputeCeilingExceeded,
    SandboxCrashError,
    SandboxExecDeadlineExceeded,
)
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.execution.step_report_transform import StepReportPresentation
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.operation.deadline import OperationDeadline, create_local_deadline
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunFail,
    RunTransitionKind,
    StartStep,
)
from perdura.kernel.run.decisions import step_terminal_from_exit
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import StepExitRecorded
from perdura.plugins.builtin.shell.driver import ShellInvocationHandle
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import JsonValue
from returns.result import Failure, Result, Success
from unit.kernel.execution.test_unsaved_interrupted_step import (
    interrupted_after_published_head,
    interrupted_without_generation,
)


def _handle_classes() -> HandleClassRegistry:
    registry = HandleClassRegistry()
    registry.register_class(ShellInvocationHandle)
    return registry


@dataclass
class _DecisionContext:
    """Storage double composing the registered Context command and projections."""

    state: ContextState = field(default_factory=state_with_active_step)
    commands: list[Command] = field(default_factory=list)
    messages: list[Message] = field(default_factory=list)

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("Foreign Context")
        return self.state

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        current = self.resident_state(context_id)
        definition = next(
            item
            for item in context_commands(
                StepExecutionConfig(runtime_operation_timeout_seconds=60)
            )
            if item.name == command.name
        )
        data = definition.input_model.model_validate(command.data)
        if not definition.authorizer(data, current):
            raise PermissionError("Context command refused")
        batch = definition.decision(data, current)
        self.state = project_context_batch(current, batch)
        self.commands.append(command)
        self.messages.extend(batch)
        return AppendReceipt(
            first_position=LogPosition(int(current.log_position) + 1),
            last_position=self.state.log_position,
            message_ids=tuple(item.meta.id for item in batch),
        )

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        raise AssertionError("Immediate decision does not subscribe")

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        raise AssertionError("Immediate decision does not read messages")

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        raise AssertionError("Immediate decision does not page messages")


def _execution() -> CommittedStepExecution:
    state = state_with_active_step()
    run = state.run(RUN_ID)
    run = run.model_copy(
        update={
            "started_at": OccurredAt(9.5),
            "admitted_message_id": MessageId("run-admitted"),
            "driver": LlmDriverSpec(
                kind=DriverKind.LLM, model_id="provider/model", description=""
            ),
        }
    )
    return CommittedStepExecution(
        goal_signature=state.record.goal_signature.model_copy(
            update={"arguments": python_value_ref("task-fixture")}
        ),
        run=run,
        attempt=AttemptOrdinal(1),
        step_id=state.steps[0].step_id,
        step_index=StepSeq(0),
        step_started_message_id=state.steps[0].started_message_id,
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Do the task.",)),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(context_id=CONTEXT_ID, goal="Run"),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id="provider/model"),
        prior_turns=(),
        window_policy=_window_policy(),
        mode=StepMode.NORMAL,
        code_history_compaction=None,
        occurred_at=OccurredAt(1.0),
    )


def _native_tool_call(code: str) -> tuple[ModelToolCall, ...]:
    return (
        ModelToolCall(
            call_id="call-test",
            name="execute_python",
            arguments={"code": code},
        ),
    )


def _completion() -> ModelCompletion:
    return ModelCompletion(
        content="Returning the computed result.",
        finish_reason="tool_calls",
        tool_calls=_native_tool_call("result = 42\n"),
        usage=UsageMetrics(
            input_tokens=1,
            cached_input_tokens=0,
            output_tokens=1,
            total_tokens=2,
            total_cost=0.0,
        ),
    )


def _window_policy() -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=8,
        code_context_keep_steps=8,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


class _RaisingPreparationResolver:
    def __init__(self, error: PythonValueUnavailable | PythonValueCorrupt) -> None:
        self.error = error

    def resolve(self, execution: CommittedStepExecution) -> StepRuntimePreparation:
        del execution
        raise self.error


class _PreparationResolver:
    def resolve(self, execution: CommittedStepExecution) -> StepRuntimePreparation:
        return StepRuntimePreparation(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=execution.step_id,
            endpoint_id=EndpointId(f"context:{CONTEXT_ID}"),
            step=execution.step_index,
            user_root=Path("/job/task"),
            workdir=Path("/job/task"),
            shared=Path("/job/shared"),
            started_at=OccurredAt(9.5),
            arguments=encoded_python_value({}),
            return_contract=None,
            context=StepContextBinding(
                goal="Run",
                revision=ContextRevision(context_id=CONTEXT_ID, revision=0),
            ),
            mailbox=execution.agent_context.visible_messages,
            dashboard=StepDashboardBinding(
                session_id=str(RUN_ID),
                channel_id="dashboard-1",
                context_id=CONTEXT_ID,
                owner_context_id=CONTEXT_ID,
                status="ready",
                display_name="Dashboard",
            ),
        )


@dataclass
class _InputResolver:
    completion: ModelCompletion
    events: list[str]
    snapshots: list[AgentPromptSnapshot] = field(default_factory=list)
    decision_deadlines: list[OperationDeadline | None] = field(default_factory=list)
    decision_local_deadlines: list[LocalDeadline] = field(default_factory=list)

    async def resolve(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: OperationDeadline | None,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion:
        del execution
        self.events.append("decision")
        self.snapshots.append(snapshot)
        self.decision_deadlines.append(deadline)
        self.decision_local_deadlines.append(execution_deadline)
        return self.completion

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None:
        del execution
        return None


async def _run(
    runtime: LiveAgentStepExecution,
    execution: CommittedStepExecution,
) -> StepExecutionReport:
    return await runtime.run(
        execution,
        execution_deadline=create_local_deadline(60.0),
    )


def _live_sandbox_runtime(sandbox: _Sandbox) -> LiveAgentStepExecution:
    return LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(_completion(), sandbox.events),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )


class _FailedInputResolver:
    async def resolve(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: OperationDeadline | None,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion:
        del execution, snapshot, deadline, execution_deadline
        raise RecordedStepInputFailed(
            SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("ProviderUnavailable"),
                developer=DeveloperDiagnostic(summary="provider unavailable"),
                agent_sentence="provider unavailable",
                details={},
            )
        )

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None:
        del execution
        return None


class _ContextOverflowInputResolver:
    async def resolve(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: OperationDeadline | None,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion:
        del execution, snapshot, deadline, execution_deadline
        raise RecordedStepInputFailed(
            SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode(ProviderErrorCode.CONTEXT_OVERFLOW.value),
                developer=DeveloperDiagnostic(
                    summary="Model inference failed after provider reliability processing"
                ),
                agent_sentence="Model inference failed after provider reliability processing",
                details={},
            )
        )

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None:
        del execution
        return None


def _published_generation() -> bytes:
    """What a sandbox dumps for a namespace that binds no Handle."""

    return encode_generation(
        NamespaceGenerationPayload(
            availability=NamespaceGenerationAvailability.AVAILABLE,
            value_graph=b"published",
            handle_bindings=(),
            observation=AgentDataPlaneNamespaceObservation(
                functions=(),
                handles=(),
                variables=(),
                variable_memory_total_bytes=0,
            ),
        )
    )


@dataclass
class _Sandbox:
    events: list[str]
    start_calls: int = 0
    executed_code: list[str] = field(default_factory=list)
    executed_deadlines: list[OperationDeadline] = field(default_factory=list)
    restored: list[bytes] = field(default_factory=list)
    closed: int = 0
    report: StepExecutionReport | None = None
    applied: list[tuple[HandleStateAssignment, ...]] = field(default_factory=list)
    observation: AgentDataPlaneNamespaceObservation = field(
        default_factory=lambda: AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        )
    )

    async def start(self) -> None:
        self.start_calls += 1
        self.events.append("start")

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        self.events.append("execute")
        self.executed_code.append(str(kwargs["canonical_code"]))
        deadline = kwargs["deadline"]
        assert isinstance(deadline, OperationDeadline)
        self.executed_deadlines.append(deadline)
        if self.report is not None:
            return self.report
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        return _published_generation()

    async def restore_namespace(self, payload: bytes) -> None:
        self.restored.append(payload)

    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        assert preparation.mailbox == ()
        return self.observation

    async def apply_handle_states(
        self,
        assignments: tuple[HandleStateAssignment, ...],
    ) -> None:
        self.events.append("apply_handle_states")
        self.applied.append(assignments)

    async def close(self) -> None:
        self.closed += 1


class _PrepareRecordingSandbox(_Sandbox):
    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        self.events.append("prepare")
        return await super().prepare_step(preparation)


@dataclass
class _ExecDeadlineCrashSandbox(_Sandbox):
    """Each `execute()` call raises a distinct-content deadline crash.

    Distinct `returncode`/`text_output` per call stands in for the real
    variability across attempts (a different submission token, a different
    spooled partial output, a different wall-clock deadline_at) -- the exact
    per-attempt volatility the resulting StepError's summary/location must
    not leak, so the no-progress rule still recognises repeats as one
    signature.
    """

    call_count: int = 0

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        del kwargs
        self.events.append("execute")
        self.call_count += 1
        raise SandboxExecDeadlineExceeded(
            f"SandboxProcess.exec_block: operation deadline expired; "
            f"task_id='task-1' submission_token='submission-{self.call_count}' "
            f"deadline_at={1000.0 + self.call_count!r}",
            text_output=f"partial output from attempt {self.call_count}",
        )


@dataclass
class _RecoversAfterOneDeadlineCrashSandbox(_Sandbox):
    """First `execute()` call expires the compute deadline; the next succeeds."""

    call_count: int = 0

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        self.events.append("execute")
        self.call_count += 1
        if self.call_count == 1:
            raise SandboxExecDeadlineExceeded(
                "SandboxProcess.exec_block: operation deadline expired; "
                "task_id='task-1' submission_token='submission-1' "
                "deadline_at=1000.0",
                text_output="partial output",
            )
        self.executed_code.append(str(kwargs["canonical_code"]))
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )


@dataclass
class _DeadlineKillsThenRestartsSandbox(_Sandbox):
    """First execute kills the residency; prepare hangs until start() again."""

    dead: bool = False
    call_count: int = 0

    async def start(self) -> None:
        self.dead = False
        await super().start()

    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        if self.dead:
            await anyio.sleep(3600)
        return await super().prepare_step(preparation)

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        self.events.append("execute")
        self.call_count += 1
        if self.call_count == 1:
            self.dead = True
            raise SandboxExecDeadlineExceeded(
                "SandboxProcess.exec_block: operation deadline expired; "
                "task_id='task-1' submission_token='submission-1' "
                "deadline_at=1000.0",
                text_output="partial output",
            )
        self.executed_code.append(str(kwargs["canonical_code"]))
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def close(self) -> None:
        self.dead = True
        await super().close()


@dataclass
class _GenericSandboxCrashSandbox(_Sandbox):
    """Each `execute()` raises a distinct-content dead-subprocess crash."""

    call_count: int = 0

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        del kwargs
        self.events.append("execute")
        self.call_count += 1
        raise SandboxCrashError(
            "Sandbox subprocess stopped "
            f"(rc={-8 - self.call_count}, pending=['exec-{self.call_count}'])"
            f"\nstderr: boom {self.call_count}",
            returncode=-8 - self.call_count,
        )


@dataclass
class _RecoversAfterOneGenericCrashSandbox(_Sandbox):
    """First `execute()` dies; the next succeeds."""

    call_count: int = 0

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        self.events.append("execute")
        self.call_count += 1
        if self.call_count == 1:
            raise SandboxCrashError(
                "Sandbox subprocess stopped (rc=-9, pending=['exec'])\nstderr: boom",
                returncode=-9,
            )
        self.executed_code.append(str(kwargs["canonical_code"]))
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )


@dataclass
class _GenericCrashKillsThenRestartsSandbox(_Sandbox):
    """First execute kills the residency; prepare hangs until start() again."""

    dead: bool = False
    call_count: int = 0

    async def start(self) -> None:
        self.dead = False
        await super().start()

    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        if self.dead:
            await anyio.sleep(3600)
        return await super().prepare_step(preparation)

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        self.events.append("execute")
        self.call_count += 1
        if self.call_count == 1:
            self.dead = True
            raise SandboxCrashError(
                "Sandbox subprocess stopped (rc=-9, pending=['exec'])\nstderr: boom",
                returncode=-9,
            )
        self.executed_code.append(str(kwargs["canonical_code"]))
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def close(self) -> None:
        self.dead = True
        await super().close()


@dataclass
class _PrepareSandboxCrashSandbox(_Sandbox):
    """prepare_step raises a distinct-content dead-subprocess crash."""

    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        del preparation
        self.events.append("prepare")
        raise SandboxCrashError(
            "Sandbox subprocess stopped (rc=-11, pending=['prepare'])\nstderr: gone",
            returncode=-11,
        )


@dataclass
class _ComputeCeilingCrashSandbox(_Sandbox):
    async def execute(self, **kwargs: object) -> StepExecutionReport:
        del kwargs
        self.events.append("execute")
        raise SandboxComputeCeilingExceeded(
            "SandboxProcess.exec_block: address-space ceiling",
            returncode=-9,
        )


class _CompactionSandbox(_Sandbox):
    async def execute(self, **kwargs: object) -> StepExecutionReport:
        self.events.append("execute")
        canonical_code = str(kwargs["canonical_code"])
        self.executed_code.append(canonical_code)
        output = StepOutput(
            value=python_value_ref("compaction-output"),
        )
        return StepExecutionReport(
            exit=StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
            transition=RunContinue(),
            returned_string="Steps 0-2 initialized the task state.",
            execution=StepExecutionRecord(
                execution_ms=0.0,
                canonical_code=canonical_code,
                runtime_context=RecordedStepRuntimeContext.record(
                    StepRuntimeContext.model_validate(kwargs["runtime_context"])
                ),
                execution_result=output,
                text_output="",
            ),
        )


async def _syscall_handler(request: SandboxSyscallRequest) -> SandboxSyscallReply:
    raise AssertionError(f"unexpected syscall request: {request!r}")


@pytest.mark.anyio
async def test_decision_and_compute_phases_mint_independent_deadlines() -> None:
    """A Step has a decision deadline and a compute deadline.

    The decision phase (the model-completion call `_resolve_step_input`
    resolves) and the compute phase (the sandboxed `exec_step`/`exec_block`
    execution) are two sequential operations within one Step, each minted its
    own fresh absolute deadline from its own configured budget, rather than
    both racing against one shared deadline. Using two very different budgets
    below and asserting each phase received exactly its own -- not the
    other's, and not a value derived from the other -- is the direct proof: a
    slow-but-progressing decision can no longer starve the compute phase's
    budget, and a long compute phase was never bounded by the decision
    phase's budget to begin with.
    """
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(events)
    decision_operation_timeout_seconds = 11.0
    compute_operation_timeout_seconds = 4321.0
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=decision_operation_timeout_seconds,
        compute_operation_timeout_seconds=compute_operation_timeout_seconds,
        decision_completion_is_streaming=lambda _execution: False,
    )

    await _run(runtime, _execution())

    (decision_deadline,) = resolver.decision_deadlines
    assert decision_deadline is not None
    assert (
        1.0 < decision_deadline.deadline_at <= 1.0 + decision_operation_timeout_seconds
    )
    (decision_local,) = resolver.decision_local_deadlines
    assert not decision_local.is_idle_only
    (compute_deadline,) = sandbox.executed_deadlines
    assert compute_deadline.deadline_at == OccurredAt(
        1.0 + compute_operation_timeout_seconds
    )
    # Neither phase's deadline is derived from the other's budget: the huge
    # gap between the two configured timeouts survives unchanged into each
    # phase's own minted deadline.
    assert compute_deadline.deadline_at != decision_deadline.deadline_at


@pytest.mark.anyio
async def test_streaming_decision_mints_an_idle_only_local_deadline() -> None:
    """A streaming decision is idle-bounded.

    A streaming complete() is bounded by stream idle liveness, not by
    decision_phase_timeout_seconds. The mint site must not hand
    create_local_deadline(decision_operation_timeout_seconds) to that path.
    """
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=11.0,
        compute_operation_timeout_seconds=4321.0,
        decision_completion_is_streaming=lambda _execution: True,
    )

    await _run(runtime, _execution())

    (decision_local,) = resolver.decision_local_deadlines
    assert decision_local.is_idle_only
    assert resolver.decision_deadlines == [None]
    (compute_deadline,) = sandbox.executed_deadlines
    assert compute_deadline.deadline_at == OccurredAt(1.0 + 4321.0)


@pytest.mark.anyio
async def test_runtime_commits_completion_before_parsing_and_sandbox_execution() -> (
    None
):
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    first = await _run(runtime, _execution())
    second = await _run(runtime, _execution().model_copy(update={"step_id": "step-2"}))

    assert isinstance(first.transition, RunContinue)
    assert first == second
    assert events == ["start", "decision", "execute", "decision", "execute"]
    assert sandbox.start_calls == 1
    assert resolver.snapshots[0].provider_messages[0].role.value == "system"


@pytest.mark.anyio
async def test_recorded_execution_states_the_completions_reasoning_content() -> None:
    """`StepExecutionRecord.reasoning_content` is attached from the raw
    `ModelCompletion` at the same site `intent_summary` is attached."""

    events: list[str] = []
    resolver = _InputResolver(
        ModelCompletion(
            content="Returning the computed result.",
            finish_reason="tool_calls",
            tool_calls=_native_tool_call("result = 42\n"),
            reasoning_content="The task asks for the answer, which is 42.",
            usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        ),
        events,
    )
    # A stub sandbox that reports no StepExecutionRecord at all (the plain
    # _Sandbox default) never exercises the attachment site; _CompactionSandbox
    # already returns one built from the real runtime_context, which is what
    # the intent_summary/reasoning_content model_copy is attached on top of.
    sandbox = _CompactionSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert report.execution is not None
    assert report.execution.intent_summary == "Returning the computed result."
    assert (
        report.execution.reasoning_content
        == "The task asks for the answer, which is 42."
    )


@pytest.mark.anyio
async def test_recorded_execution_states_the_completions_reasoning_continuity() -> None:
    """`StepExecutionRecord.reasoning_continuity` is attached from the raw
    `ModelCompletion` at the same site `reasoning_content` is."""

    continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex",
        items=[{"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}],
    )
    events: list[str] = []
    resolver = _InputResolver(
        ModelCompletion(
            content="Returning the computed result.",
            finish_reason="tool_calls",
            tool_calls=_native_tool_call("result = 42\n"),
            reasoning_continuity=continuity,
            usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        ),
        events,
    )
    sandbox = _CompactionSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert report.execution is not None
    assert report.execution.reasoning_continuity == continuity


@pytest.mark.anyio
async def test_completion_without_reasoning_content_records_none() -> None:
    """A provider response carrying no reasoning content records
    `reasoning_content = None`, not a fabricated or re-derived value."""

    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _CompactionSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert report.execution is not None
    assert report.execution.reasoning_content is None


@pytest.mark.anyio
async def test_code_only_normal_completion_executes_without_agent_summary() -> None:
    events: list[str] = []
    resolver = _InputResolver(
        ModelCompletion(
            content="",
            finish_reason="tool_calls",
            tool_calls=_native_tool_call("result = 42\n"),
            usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        ),
        events,
    )
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert isinstance(report.exit, StepCompletedExit)
    assert events == ["start", "decision", "execute"]


@pytest.mark.anyio
async def test_recorded_provider_failure_becomes_a_terminal_step_report() -> None:
    events: list[str] = []
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_FailedInputResolver(),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert report.exit.kind is StepExitKind.ERROR
    assert report.exit.error.developer.summary == "provider unavailable"
    assert report.transition.kind is RunTransitionKind.FAIL
    assert report.transition.error.developer.summary == "provider unavailable"
    assert events == ["start"]


@pytest.mark.anyio
async def test_context_overflow_is_agent_correctable_not_a_task_failure() -> None:
    """PROVIDER-OVERFLOW-002: unlike a generic provider failure, a
    CONTEXT_OVERFLOW rejection keeps the Task ACTIVE (FAILED/CONTINUE) instead
    of failing it (ERROR/FAIL), so the continuation builder gets a chance to
    compact Code History and retry rather than surfacing an opaque failure to
    the operator."""
    events: list[str] = []
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_ContextOverflowInputResolver(),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert report.exit.kind is StepExitKind.FAILED
    assert report.transition.kind is RunTransitionKind.CONTINUE
    assert events == ["start"]


@dataclass
class _ScriptedStepLlm:
    async def prepare(self, model_id: str) -> None:
        del model_id

    results: list[Result[ModelCompletion, ProviderError]]
    calls: int = 0

    async def complete(
        self,
        *,
        deadline: LocalDeadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        appended_messages: tuple[object, ...] = (),
    ) -> Result[ModelCompletion, ProviderError]:
        del deadline, model_id, snapshot, context_id, run_id, step_id, appended_messages
        self.calls += 1
        return self.results.pop(0)


def _text_only(
    content: str, *, finish_reason: str = "stop"
) -> Result[ModelCompletion, ProviderError]:
    return Success(
        ModelCompletion(
            content=content,
            finish_reason=finish_reason,
            usage=UsageMetrics(input_tokens=2, output_tokens=3, total_tokens=5),
        )
    )


def _provider_failure(
    code: ProviderErrorCode,
    *,
    context: dict[str, JsonValue] | None = None,
) -> Result[ModelCompletion, ProviderError]:
    return Failure(
        ProviderError(
            category=ProviderErrorCategory.RESPONSE,
            code=code,
            summary="provider rejected the request",
            location="test.scripted_llm",
            context={} if context is None else context,
        )
    )


def _live_decision_runtime(
    llm: _ScriptedStepLlm,
    sandbox: _Sandbox,
    access: _DecisionContext | None = None,
) -> LiveAgentStepExecution:
    """The runtime over the real live provider and the real recorded resolver."""

    selected = _DecisionContext() if access is None else access
    return LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=RecordedStepInputResolver(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            access=selected,
            provider=LiveStepInputProvider(llm=llm),
            clock=lambda: OccurredAt(1.0),
            settlement_timeout_seconds=5.0,
        ),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=selected,
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )


def _step_execution(step_number: int) -> CommittedStepExecution:
    return _execution().model_copy(
        update={
            "step_id": _execution().step_id
            if step_number == 0
            else StepId(f"step-{step_number}"),
            "step_index": StepSeq(step_number),
        }
    )


@dataclass(frozen=True)
class _SettledStep:
    classified: RecordStepExit
    batch: tuple[Message, ...]
    state: ContextState


async def _settle_steps(
    runtime: LiveAgentStepExecution,
    step_count: int,
    *,
    max_steps_without_progress: int = 3,
    context: _DecisionContext | None = None,
) -> tuple[_SettledStep, ...]:
    selected = _DecisionContext() if context is None else context
    state = selected.state
    lane = pending_lane_from(context_message_registry())
    definitions = context_commands(
        StepExecutionConfig(
            runtime_operation_timeout_seconds=60,
            max_steps_without_progress=max_steps_without_progress,
        )
    )
    settled: list[_SettledStep] = []
    for index in range(step_count):
        if index:
            start = StartStep(
                context_id=CONTEXT_ID,
                run_id=RUN_ID,
                step_id=StepId(f"step-{index}"),
                seq=StepSeq(index),
                attempt=AttemptOrdinal(1),
                inbox_message_ids=pending_inbox_ids_for_mode(
                    state, state.run(RUN_ID), StepMode.NORMAL, lane
                ),
                wake_message_ids=next_step_wake_message_ids(
                    state, state.run(RUN_ID), lane, context_message_registry()
                ),
                mode=StepMode.NORMAL,
                message_id=MessageId(f"step-{index}-started"),
                occurred_at=OccurredAt(3.0 + index),
                source=SOURCE,
            )
            definition = next(
                item for item in definitions if str(item.name) == "run.start_step"
            )
            state = project_context_batch(state, definition.decision(start, state))
        step = state.steps[-1]
        execution = _step_execution(index).model_copy(
            update={
                "step_id": step.step_id,
                "step_started_message_id": step.started_message_id,
            }
        )
        selected.state = state
        report = await _run(runtime, execution)
        state = selected.state
        command = RecordStepExit(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=step.step_id,
            attempt=AttemptOrdinal(1),
            terminal=step_terminal_from_exit(
                report.exit, report.execution, report.namespace_manifest_sha256
            ),
            transition=report.transition,
            execution=report.execution,
            message_id=MessageId(f"step-{index}-terminal"),
            occurred_at=OccurredAt(3.5 + index),
            source=SOURCE,
        )
        definition = next(
            item for item in definitions if str(item.name) == "run.record_step_exit"
        )
        batch = definition.decision(command, state)
        fact = next(
            item.data for item in batch if isinstance(item.data, StepExitRecorded)
        )
        classified = command.model_copy(
            update={"terminal": fact.terminal, "transition": fact.transition}
        )
        state = project_context_batch(state, batch)
        selected.state = state
        settled.append(_SettledStep(classified=classified, batch=batch, state=state))
    return tuple(settled)


@pytest.mark.anyio
async def test_a_reply_is_corrected_within_one_recorded_decision() -> None:
    reply = "  Still nothing new. Parking until next wake.\n"
    access = _DecisionContext()
    sandbox = _Sandbox([])
    llm = _ScriptedStepLlm([_text_only(reply), Success(_completion())])
    runtime = _live_decision_runtime(llm, sandbox, access)

    report = await _run(runtime, _step_execution(0))

    assert isinstance(report.exit, StepCompletedExit)
    assert llm.calls == 2
    assert sandbox.executed_code == ["result = 42\n"]
    (operation,) = access.state.operations.operations
    assert operation.outcome is OperationOutcome.SUCCEEDED
    completion = ModelCompletion.model_validate(operation.succeeded_result.value)
    assert completion.content == _completion().content
    assert len(completion.prior_attempts) == 1


@pytest.mark.anyio
async def test_the_next_step_report_states_the_missing_call() -> None:
    """NO-CALL-TURN-IS-REPORTED-TO-THE-AGENT, for a completion with no call and
    no visible text (REPLY-PARK-007) whose finish reason is not continued: the
    failed Step has no execution record; its committed step.report is what the
    next Step reads."""

    blank = "  \n"
    access = _DecisionContext()
    runtime = _live_decision_runtime(
        _ScriptedStepLlm([_text_only(blank, finish_reason="content_filter")]),
        _Sandbox([]),
        access,
    )

    (settled,) = await _settle_steps(runtime, 1, context=access)

    (report_message,) = (
        fact for fact in observations(settled.batch) if fact.meta.name == STEP_REPORT
    )
    projected = StepReportPresentation()(report_message, AgentViewContext())
    committed_error = settled.classified.terminal.error
    assert committed_error.agent_sentence
    assert committed_error.agent_sentence != committed_error.developer.summary
    assert projected.data["outcome"] == "failed"
    assert projected.data["error_sentence"] == committed_error.agent_sentence
    (operation,) = access.state.operations.operations
    assert operation.error is not None
    assert operation.error.details["content_excerpt"] == blank


@pytest.mark.anyio
async def test_repeated_turns_without_a_call_reach_the_no_progress_limit() -> None:
    """At the default limit of 3, the first failure is a new observation and
    the next three are not; the third of those ends the Run.

    These finish reasons are not continued inside the decision, so each one is
    its own failed Step.
    """

    llm = _ScriptedStepLlm(
        [
            _text_only(" ", finish_reason="content_filter"),
            _text_only("  ", finish_reason="content_filter"),
            _text_only("\n", finish_reason="content_filter"),
            _text_only("\t", finish_reason="content_filter"),
        ]
    )
    access = _DecisionContext()
    runtime = _live_decision_runtime(llm, _Sandbox([]), access)

    first, second, third, fourth = await _settle_steps(runtime, 4, context=access)

    assert [
        settled.classified.terminal.progress.streak
        for settled in (first, second, third, fourth)
        if settled.classified.terminal.progress is not None
    ] == [0, 1, 2, 3]
    assert isinstance(third.classified.transition, RunContinue)
    (warned,) = (
        fact for fact in observations(third.batch) if fact.meta.name == STEP_REPORT
    )
    assert warned.data.no_progress_since == (
        second.state.step(second.classified.step_id).seq
    )
    assert fourth.classified.terminal.kind is StepTerminalKind.FAILED
    assert isinstance(fourth.classified.transition, RunFail)
    assert fourth.classified.transition.origin is RunFailureClaimOrigin.SYSTEM_LIMIT
    assert fourth.state.run(RUN_ID).phase is RunPhase.FAILED
    assert (
        fourth.state.run(RUN_ID).failure_claim_origin
        is RunFailureClaimOrigin.SYSTEM_LIMIT
    )


@pytest.mark.anyio
async def test_a_turn_with_code_after_a_turn_without_runs_and_restarts_the_count() -> (
    None
):
    """NO-CALL-TURN-THEN-CODE-CONTINUES.

    Two blank replies and then code are one Step. The next missing call, on a
    finish reason that is not continued, is the first failed Step.
    """

    llm = _ScriptedStepLlm(
        [
            _text_only("\t"),
            _text_only(" "),
            Success(_completion()),
            _text_only("\n", finish_reason="content_filter"),
        ]
    )
    sandbox = _Sandbox([])
    access = _DecisionContext()
    runtime = _live_decision_runtime(llm, sandbox, access)

    with_code, after_code = await _settle_steps(runtime, 2, context=access)

    assert with_code.classified.terminal.kind is StepTerminalKind.COMPLETED
    assert isinstance(with_code.classified.transition, RunContinue)
    assert after_code.classified.terminal.kind is StepTerminalKind.FAILED
    assert isinstance(after_code.classified.transition, RunContinue)
    assert after_code.classified.terminal.progress is not None
    assert after_code.classified.terminal.progress.streak == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "provider_result",
    [
        pytest.param(
            _provider_failure(ProviderErrorCode.UNAVAILABLE), id="unavailable"
        ),
        pytest.param(
            _provider_failure(
                ProviderErrorCode.INVALID_RESPONSE,
                context={"response_shape": "malformed_tool_arguments"},
            ),
            id="another-invalid-response-shape",
        ),
    ],
)
async def test_other_decision_failures_still_fail_the_task(
    provider_result: Result[ModelCompletion, ProviderError],
) -> None:
    """OTHER-DECISION-FAILURES-STAY-TERMINAL."""

    sandbox = _Sandbox([])
    runtime = _live_decision_runtime(_ScriptedStepLlm([provider_result]), sandbox)

    report = await _run(runtime, _step_execution(0))

    assert isinstance(report.exit, StepErroredExit)
    assert isinstance(report.transition, RunFail)
    assert report.transition.origin is RunFailureClaimOrigin.SYSTEM_TERMINAL


@pytest.mark.anyio
async def test_exec_deadline_crash_is_agent_correctable_not_a_task_failure() -> None:
    """EXEC-DEADLINE-RECOVERY-001: the exec-step compute deadline expiring is
    Agent-correctable -- the Agent's own code simply ran long -- so it keeps
    the Task ACTIVE (FAILED/CONTINUE) with the typed deadline signature,
    exactly mirroring the CONTEXT_OVERFLOW pattern above."""
    events: list[str] = []
    sandbox = _ExecDeadlineCrashSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(_completion(), events),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert isinstance(report.exit, StepFailedExit)
    assert report.exit.kind is StepExitKind.FAILED
    assert report.exit.error.category is ErrorCategory.RESOURCE_EXHAUSTED
    assert report.exit.error.location == EXEC_DEADLINE_STEP_ERROR_LOCATION
    assert report.exit.error.developer.summary == EXEC_DEADLINE_STEP_ERROR_SUMMARY
    assert isinstance(report.transition, RunContinue)
    assert report.transition.kind is RunTransitionKind.CONTINUE
    assert events == ["start", "decision", "execute"]


@pytest.mark.anyio
async def test_exec_deadline_crash_signature_is_stable_across_distinct_crashes() -> (
    None
):
    """The StepError's (category, location, summary) is exactly what
    the no-progress rule digests as a failure signature. Two deadline
    crashes with distinct submission tokens, deadlines, and spooled output
    (the real per-attempt volatility) must still produce an identical
    signature, or repeated instances would never be recognised as the same
    failure and the no-progress limit could
    never fire."""
    events: list[str] = []
    sandbox = _ExecDeadlineCrashSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(_completion(), events),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    first = await _run(runtime, _execution())
    second = await _run(runtime, _execution())

    assert sandbox.call_count == 2
    assert first.exit.error.category == second.exit.error.category
    assert first.exit.error.location == second.exit.error.location
    assert first.exit.error.developer.summary == second.exit.error.developer.summary


@pytest.mark.anyio
async def test_exec_deadline_crash_recovers_on_the_next_attempt() -> None:
    """The recoverable-once-then-succeeds path: a Step that hit the compute
    deadline is Agent-correctable, so the very next attempt at the same Step
    can still complete normally."""
    events: list[str] = []
    sandbox = _RecoversAfterOneDeadlineCrashSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(_completion(), events),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    first = await _run(runtime, _execution())
    second = await _run(runtime, _execution())

    assert isinstance(first.exit, StepFailedExit)
    assert isinstance(first.transition, RunContinue)
    assert isinstance(second.exit, StepCompletedExit)
    assert sandbox.call_count == 2


@pytest.mark.anyio
async def test_exec_deadline_next_run_reaches_the_decision_provider() -> None:
    """DEADLINE-NEXT-INFER-001: after the compute deadline kills the
    residency, the next run must start a fresh process and reach the input
    resolver. A prepare_step that hangs on the dead process is the reported
    0-infer hang; FAILED/CONTINUE alone is not this bar."""
    events: list[str] = []
    sandbox = _DeadlineKillsThenRestartsSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(_completion(), events),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    first = await _run(runtime, _execution())
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        second = await _run(runtime, _execution())

    assert isinstance(first.exit, StepFailedExit)
    assert isinstance(first.transition, RunContinue)
    assert first.exit.error.location == EXEC_DEADLINE_STEP_ERROR_LOCATION
    assert isinstance(second.exit, StepCompletedExit)
    assert events.count("decision") == 2
    assert sandbox.start_calls == 2
    assert sandbox.closed >= 1


@pytest.mark.anyio
async def test_a_generic_sandbox_crash_is_agent_correctable_not_a_task_failure() -> (
    None
):
    """SANDBOX-DEATH-001: a dead subprocess is Agent-correctable -- FAILED/
    CONTINUE -- instead of crashing the Task. SUPERSEDES the previous
    uncaught FAIL_TASK contract for plain SandboxCrashError."""
    events: list[str] = []
    sandbox = _GenericSandboxCrashSandbox(events)
    runtime = _live_sandbox_runtime(sandbox)

    report = await _run(runtime, _execution())

    assert isinstance(report.exit, StepFailedExit)
    assert report.exit.kind is StepExitKind.FAILED
    assert report.exit.error.category is ErrorCategory.SANDBOX_FAILED
    assert report.exit.error.location == SANDBOX_DEATH_STEP_ERROR_LOCATION
    assert report.exit.error.developer.summary == SANDBOX_DEATH_STEP_ERROR_SUMMARY
    assert isinstance(report.transition, RunContinue)
    assert report.transition.kind is RunTransitionKind.CONTINUE
    assert sandbox.closed >= 1
    await _run(runtime, _execution())
    assert events.count("start") == 2
    assert events == ["start", "decision", "execute"] * 2


@pytest.mark.anyio
async def test_a_generic_sandbox_crash_signature_is_stable_across_distinct_crashes() -> (
    None
):
    """SANDBOX-DEATH-002: returncode, pending futures, and stderr must not
    enter the StepError signature, or consecutive deaths would never fuse."""
    events: list[str] = []
    sandbox = _GenericSandboxCrashSandbox(events)
    runtime = _live_sandbox_runtime(sandbox)

    first = await _run(runtime, _execution())
    second = await _run(runtime, _execution())

    assert sandbox.call_count == 2
    assert first.exit.error.category == second.exit.error.category
    assert first.exit.error.location == second.exit.error.location
    assert first.exit.error.developer.summary == second.exit.error.developer.summary
    assert first.exit.error.location == SANDBOX_DEATH_STEP_ERROR_LOCATION
    assert first.exit.error.developer.summary == SANDBOX_DEATH_STEP_ERROR_SUMMARY


@pytest.mark.anyio
async def test_a_generic_sandbox_crash_recovers_on_the_next_attempt() -> None:
    """SANDBOX-DEATH-003: a Step that hit one dead-subprocess crash can still
    complete on the next run of the same execution."""
    events: list[str] = []
    sandbox = _RecoversAfterOneGenericCrashSandbox(events)
    runtime = _live_sandbox_runtime(sandbox)

    first = await _run(runtime, _execution())
    second = await _run(runtime, _execution())

    assert isinstance(first.exit, StepFailedExit)
    assert isinstance(first.transition, RunContinue)
    assert isinstance(second.exit, StepCompletedExit)
    assert sandbox.call_count == 2


@pytest.mark.anyio
async def test_a_generic_sandbox_crash_next_run_reaches_the_decision_provider() -> None:
    """SANDBOX-DEATH-003: after a dead subprocess, the next run must start a
    fresh process and reach the input resolver rather than hanging on
    prepare_step."""
    events: list[str] = []
    sandbox = _GenericCrashKillsThenRestartsSandbox(events)
    runtime = _live_sandbox_runtime(sandbox)

    first = await _run(runtime, _execution())
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        second = await _run(runtime, _execution())

    assert isinstance(first.exit, StepFailedExit)
    assert isinstance(first.transition, RunContinue)
    assert first.exit.error.location == SANDBOX_DEATH_STEP_ERROR_LOCATION
    assert isinstance(second.exit, StepCompletedExit)
    assert events.count("decision") == 2
    assert sandbox.start_calls == 2
    assert sandbox.closed >= 1


@pytest.mark.anyio
async def test_repeated_sandbox_deaths_reach_the_no_progress_limit() -> None:
    """SANDBOX-DEATH-004: after the first death, three identical deaths that
    observe nothing new become a Run failure through the no-progress limit."""
    events: list[str] = []
    runtime = _live_sandbox_runtime(_GenericSandboxCrashSandbox(events))

    settled = await _settle_steps(runtime, 4)

    assert all(
        step.classified.terminal.kind is StepTerminalKind.FAILED for step in settled
    )
    assert all(
        isinstance(step.classified.transition, RunContinue) for step in settled[:3]
    )
    assert isinstance(settled[3].classified.transition, RunFail)


@pytest.mark.anyio
async def test_prepare_and_execute_sandbox_deaths_share_one_signature() -> None:
    """SANDBOX-DEATH-005: a death at prepare_step and a death at execute
    commit the same StepError, so consecutive mixed-stage deaths fuse."""
    execute_runtime = _live_sandbox_runtime(_GenericSandboxCrashSandbox([]))
    prepare_sandbox = _PrepareSandboxCrashSandbox([])
    prepare_runtime = _live_sandbox_runtime(prepare_sandbox)

    execute_report = await _run(execute_runtime, _execution())
    prepare_report = await _run(prepare_runtime, _execution())

    assert isinstance(execute_report.exit, StepFailedExit)
    assert isinstance(prepare_report.exit, StepFailedExit)
    assert isinstance(execute_report.transition, RunContinue)
    assert isinstance(prepare_report.transition, RunContinue)
    assert execute_report.exit.error.category == prepare_report.exit.error.category
    assert execute_report.exit.error.location == prepare_report.exit.error.location
    assert (
        execute_report.exit.error.developer.summary
        == prepare_report.exit.error.developer.summary
    )
    assert prepare_sandbox.closed >= 1


def _python_value_fail_runtime(
    error: PythonValueUnavailable | PythonValueCorrupt,
) -> tuple[LiveAgentStepExecution, _PrepareRecordingSandbox]:
    events: list[str] = []
    sandbox = _PrepareRecordingSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(_completion(), events),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_RaisingPreparationResolver(error),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )
    return runtime, sandbox


def _assert_python_value_task_fail(
    report: StepExecutionReport,
    *,
    python_value_id: object,
    slot: str,
    kind: str,
) -> None:
    assert isinstance(report.exit, StepErroredExit)
    assert report.exit.kind is StepExitKind.ERROR
    assert report.exit.error.category is ErrorCategory.EXECUTION_FAILED
    assert report.exit.error.location == PYTHON_VALUE_PREPARE_ERROR_LOCATION
    assert str(python_value_id) in report.exit.error.developer.summary
    assert slot in report.exit.error.developer.summary
    assert kind in report.exit.error.developer.summary
    assert isinstance(report.transition, RunFail)
    assert report.transition.kind is RunTransitionKind.FAIL
    assert report.transition.origin is RunFailureClaimOrigin.SYSTEM_TERMINAL
    assert report.transition.error.category is ErrorCategory.EXECUTION_FAILED
    assert (
        report.transition.error.developer.summary == report.exit.error.developer.summary
    )


@pytest.mark.anyio
async def test_a_missing_task_arguments_blob_fails_the_task() -> None:
    """PVB-001: a missing arguments graph is Host integrity, not CONTINUE."""

    execution = _execution()
    python_value_id = execution.goal_signature.arguments.python_value_id
    runtime, sandbox = _python_value_fail_runtime(
        PythonValueUnavailable(
            "referenced Python value is unavailable",
            python_value_id=python_value_id,
        )
    )

    report = await _run(runtime, execution)

    _assert_python_value_task_fail(
        report,
        python_value_id=python_value_id,
        slot="arguments",
        kind="unavailable",
    )
    assert sandbox.events == ["start"]


@pytest.mark.anyio
async def test_a_corrupt_return_contract_blob_fails_the_task() -> None:
    """PVB-001: a corrupt return-contract graph uses the same typed fail."""

    execution = _execution()
    contract_ref = python_value_ref("task-fixture", "contract")
    execution = execution.model_copy(
        update={
            "goal_signature": execution.goal_signature.model_copy(
                update={"return_contract": contract_ref}
            )
        }
    )
    runtime, sandbox = _python_value_fail_runtime(
        PythonValueCorrupt(
            "referenced Python value is corrupt",
            python_value_id=contract_ref.python_value_id,
        )
    )

    report = await _run(runtime, execution)

    _assert_python_value_task_fail(
        report,
        python_value_id=contract_ref.python_value_id,
        slot="return-contract",
        kind="corrupt",
    )
    assert sandbox.events == ["start"]


@pytest.mark.anyio
async def test_a_compute_ceiling_crash_still_reaches_the_actor_crash_path() -> None:
    """SANDBOX-DEATH negative: a compute-ceiling crash is not a dead
    subprocess the Agent can correct by retrying in a fresh sandbox."""
    events: list[str] = []
    sandbox = _ComputeCeilingCrashSandbox(events)
    runtime = _live_sandbox_runtime(sandbox)

    with pytest.raises(SandboxComputeCeilingExceeded) as failure:
        await _run(runtime, _execution())

    assert type(failure.value) is SandboxComputeCeilingExceeded
    assert events == ["start", "decision", "execute"]


@pytest.mark.anyio
async def test_a_recorded_reply_without_python_fails_without_execution() -> None:
    """A retained text reply never becomes executable suspension code."""

    events: list[str] = []
    resolver = _InputResolver(
        ModelCompletion(
            content="Hello! How can I help you today?",
            usage=UsageMetrics(input_tokens=2, output_tokens=3, total_tokens=5),
            finish_reason="stop",
        ),
        events,
    )
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    report = await _run(runtime, _execution())

    assert isinstance(report.exit, StepFailedExit)
    assert report.exit.error.expected
    assert report.exit.error.agent_sentence.strip()
    assert isinstance(report.transition, RunContinue)
    assert sandbox.executed_code == []


@pytest.mark.anyio
async def test_runtime_renders_the_exact_live_namespace_observation() -> None:
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(
        events,
        observation=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(
                AgentDataPlaneVariable(
                    public_path="answer",
                    value_type="int",
                    bounded_value_excerpt="42",
                    estimated_bytes=5,
                ),
            ),
            variable_memory_total_bytes=5,
        ),
    )
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    await _run(runtime, _execution())

    data_plane = resolver.snapshots[0].data_plane_content
    assert "[Variables]" in data_plane
    # The live observation renders as access-path namespace notation, not JSON.
    assert "answer: int = 42" in data_plane


@pytest.mark.anyio
async def test_runtime_owns_namespace_restore_dump_and_close() -> None:
    events: list[str] = []
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(_completion(), events),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )

    generation = encode_generation(
        NamespaceGenerationPayload(
            availability=NamespaceGenerationAvailability.AVAILABLE,
            value_graph=b"checkpoint",
            handle_bindings=(),
            observation=AgentDataPlaneNamespaceObservation(
                functions=(),
                handles=(),
                variables=(),
                variable_memory_total_bytes=0,
            ),
        )
    )

    await runtime.restore_namespace(
        generation,
        MessageId("step-terminal-1"),
        expected_step_terminal_message_id=MessageId("step-terminal-1"),
        environment_replaced=False,
    )
    assert await runtime.dump_namespace() == _published_generation()
    await runtime.close()
    await runtime.close()

    forwarded = [
        NamespaceRestorePayload.model_validate(load_namespace(payload))
        for payload in sandbox.restored
    ]
    assert forwarded == [NamespaceRestorePayload(value_graph=b"checkpoint", handles=())]
    assert sandbox.closed == 1


@pytest.mark.anyio
async def test_compression_uses_the_ordinary_prompt_and_continues_task() -> None:
    events: list[str] = []
    sandbox = _CompactionSandbox(events)
    resolver = _InputResolver(
        ModelCompletion(
            content="",
            finish_reason="tool_calls",
            tool_calls=_native_tool_call(
                "compressed_code_history = 'Steps 0-2 initialized the task state.'"
            ),
            usage=_completion().usage,
        ),
        events,
    )
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )
    plan = CodeHistoryCompactionPlan(
        mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        source_characters=0,
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(2),
        ),
        keep_steps=2,
    )
    execution = _execution().model_copy(
        update={
            "mode": StepMode.COMPRESSION,
            "code_history_compaction": CodeHistoryCompactionRequest(
                plan=plan,
                source_text="[step index=0 outcome=completed]\nvalue = 1",
            ),
        }
    )

    report = await _run(runtime, execution)

    assert isinstance(report.exit, StepCompletedExit)
    assert isinstance(report.transition, RunContinue)
    assert report.exit.output.value is None
    assert report.execution is not None
    assert report.execution.code_history_compaction_result == (
        "Steps 0-2 initialized the task state."
    )
    assert sandbox.start_calls == 0
    assert sandbox.executed_code == []
    snapshot = resolver.snapshots[0]
    assert snapshot.retained_turns == ()
    await _run(runtime, _execution())
    ordinary_snapshot = resolver.snapshots[1]
    assert snapshot.static_prompt_content == ordinary_snapshot.static_prompt_content
    assert tuple(message.role for message in snapshot.provider_messages) == tuple(
        message.role for message in ordinary_snapshot.provider_messages
    )


@pytest.mark.anyio
async def test_invalid_compression_output_is_one_corrective_failure() -> None:
    events: list[str] = []
    sandbox = _CompactionSandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=_InputResolver(
            ModelCompletion(
                content="",
                finish_reason="tool_calls",
                tool_calls=_native_tool_call("other = 'not allowed'"),
                usage=_completion().usage,
            ),
            events,
        ),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )
    execution = _execution().model_copy(
        update={
            "mode": StepMode.COMPRESSION,
            "code_history_compaction": CodeHistoryCompactionRequest(
                plan=CodeHistoryCompactionPlan(
                    mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
                    source_characters=0,
                    source_step_range=CodeHistorySourceRange(
                        start_step_index=StepSeq(0),
                        end_step_index=StepSeq(2),
                    ),
                    keep_steps=2,
                ),
                source_text="[step index=0 outcome=completed]\nvalue = 1",
            ),
        }
    )

    report = await _run(runtime, execution)

    assert report.exit.kind is StepExitKind.FAILED
    assert isinstance(report.transition, RunContinue)


def _turn(step_index: int) -> AgentGenerationTurn:
    execution = _execution()
    started_at = execution.run.started_at
    assert started_at is not None
    return AgentGenerationTurn(
        step_id=StepId(f"step-{step_index}"),
        step_index=StepSeq(step_index),
        mailbox_content=f"turn {step_index}",
        completion=None,
        definition=capture_definition(
            context=execution.agent_context,
            run=execution.run,
            namespace=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            run_started_at=started_at,
        ),
    )


@pytest.mark.anyio
async def test_the_renderer_retains_turns_by_the_steps_own_recorded_window() -> None:
    """PROMPT-TAIL-005: render_agent_prompt reads the Step's recorded window
    carried on CommittedStepExecution rather than any executor-level policy.

    LiveAgentStepExecution takes no window of its own any more -- the only
    window a rendered snapshot can retain by is the one this exact execution
    carries, so two runs of the same runtime with different recorded windows
    retain different turns.
    """

    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(events)
    runtime = LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )
    prior_turns = tuple(_turn(index) for index in range(5))
    wide_window = AgentPromptWindowPolicy(
        observation_window=5,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.JUMPING,
        ceiling=5,
        floor=0,
        replay_retained_calls=False,
    )
    narrow_window = AgentPromptWindowPolicy(
        observation_window=2,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.JUMPING,
        ceiling=2,
        floor=3,
        replay_retained_calls=False,
    )
    wide_execution = _execution().model_copy(
        update={
            "step_index": StepSeq(5),
            "prior_turns": prior_turns,
            "window_policy": wide_window,
        }
    )
    narrow_execution = _execution().model_copy(
        update={
            "step_id": StepId("step-narrow"),
            "step_index": StepSeq(5),
            "prior_turns": prior_turns,
            "window_policy": narrow_window,
        }
    )

    await _run(runtime, wide_execution)
    await _run(runtime, narrow_execution)

    wide_snapshot, narrow_snapshot = resolver.snapshots
    assert tuple(int(turn.step_index) for turn in wide_snapshot.retained_turns) == (
        0,
        1,
        2,
        3,
        4,
    )
    assert tuple(int(turn.step_index) for turn in narrow_snapshot.retained_turns) == (
        3,
        4,
    )
    assert narrow_snapshot.window_policy == narrow_window


# A Step resolves the Handles it observes.

_HELD_OPERATION_ID = OperationId("handle:shell:job-1:invocation-1")


def _settled_handle_operation() -> OperationState:
    return OperationState(
        operations=(
            OperationRecord(
                operation_id=_HELD_OPERATION_ID,
                context_id=CONTEXT_ID,
                run_id=RUN_ID,
                origin=StepOperationOrigin(step_id=StepId("step-spawn")),
                request=SyscallRequest(
                    name=SyscallName("shell.invocation"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                ),
                request_message_id=MessageId("request-invocation"),
                deadline_at=None,
                requested_at=OccurredAt(0.25),
                phase=OperationPhase.SETTLED,
                outcome=OperationOutcome.SUCCEEDED,
                terminal_message_id=MessageId("terminal-invocation"),
                terminal_at=OccurredAt(0.75),
                result=SyscallResult(value={"stdout": "done"}),
            ),
        )
    )


def _held_handle(result: ResultState) -> AgentDataPlaneNamespaceObservation:
    states = HandleStates(result=result)
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="job",
                handle_type="ShellInvocationHandle",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=HandleStateResult(
                    kind="shell_invocation",
                    identity={"operation_id": str(_HELD_OPERATION_ID)},
                    reference=states.reference,
                    result=states.result,
                    summary=handle_state_summary("shell_invocation", states),
                ),
            ),
        ),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _handle_resolving_runtime(
    sandbox: _Sandbox,
    resolver: _InputResolver,
) -> LiveAgentStepExecution:
    return LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(
            state_with_active_step().model_copy(
                update={"operations": _settled_handle_operation()}
            )
        ),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )


@pytest.mark.anyio
async def test_a_settled_handle_is_resolved_before_the_prompt_and_the_code() -> None:
    """HRO-STATES-ARE-REFRESHED: the prompt and the sandbox get the ending."""

    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(events, observation=_held_handle(ResultState.PENDING))

    await _run(_handle_resolving_runtime(sandbox, resolver), _execution())

    assert events.index("apply_handle_states") < events.index("decision")
    assert events.index("decision") < events.index("execute")
    ((assignment,),) = sandbox.applied
    assert assignment.handle_type == "ShellInvocationHandle"
    assert assignment.identity == {"operation_id": str(_HELD_OPERATION_ID)}
    assert assignment.states == HandleStates(result=ResultState.COMPLETED)
    (snapshot,) = resolver.snapshots
    assert snapshot.namespace_observation is not None
    (rendered_from,) = snapshot.namespace_observation.handles
    assert rendered_from.state.result is ResultState.COMPLETED
    assert rendered_from.operation is not None
    assert rendered_from.operation.outcome is OperationOutcome.SUCCEEDED


@pytest.mark.anyio
async def test_a_sandbox_that_reports_the_resolved_states_is_sent_no_request() -> None:
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(events, observation=_held_handle(ResultState.COMPLETED))

    await _run(_handle_resolving_runtime(sandbox, resolver), _execution())

    assert sandbox.applied == []
    (snapshot,) = resolver.snapshots
    assert snapshot.namespace_observation is not None
    (rendered_from,) = snapshot.namespace_observation.handles
    assert rendered_from.operation is not None


@dataclass
class _RecordedDecisionResolver(_InputResolver):
    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None:
        del execution
        return self.completion


@pytest.mark.anyio
async def test_a_replayed_decision_still_gives_the_sandbox_the_resolved_states() -> (
    None
):
    """The code of a recorded decision reads the states, though no prompt is rendered."""

    events: list[str] = []
    resolver = _RecordedDecisionResolver(_completion(), events)
    sandbox = _Sandbox(events, observation=_held_handle(ResultState.PENDING))

    await _run(_handle_resolving_runtime(sandbox, resolver), _execution())

    assert resolver.snapshots == []
    assert [len(assignments) for assignments in sandbox.applied] == [1]
    assert events.index("apply_handle_states") < events.index("execute")


def _runtime_for(
    state: ContextState, resolver: _InputResolver, sandbox: _Sandbox
) -> LiveAgentStepExecution:
    return LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_execution().run,
        handle_classes=_handle_classes(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_DecisionContext(state),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )


def _namespace_recovery_body(snapshot: AgentPromptSnapshot) -> str | None:
    assert snapshot.current_state is not None
    sections = tuple(
        section
        for section in snapshot.current_state.sections
        if section.kind is AgentDataPlaneSectionKind.NAMESPACE_RECOVERY
    )
    if not sections:
        return None
    assert len(sections) == 1
    return sections[0].body


@pytest.mark.anyio
async def test_a_fresh_start_states_no_interrupted_namespace() -> None:
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    runtime = _runtime_for(state_with_active_step(), resolver, _Sandbox(events))
    runtime.start_without_namespace(
        expected_step_terminal_message_id=None,
        environment_replaced=False,
    )

    await _run(runtime, _execution())

    snapshot = resolver.snapshots[0]
    assert snapshot.current_state is not None
    assert _namespace_recovery_body(snapshot) is None
    assert snapshot.current_state.full_reason is FullStateReason.NO_ANCHOR


@pytest.mark.anyio
async def test_a_replaced_first_step_with_no_generation_states_that_fact() -> None:
    """A whole-Host interruption before any generation names no snapshot Step."""

    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    runtime = _runtime_for(interrupted_without_generation(), resolver, _Sandbox(events))
    runtime.start_without_namespace(
        expected_step_terminal_message_id=None,
        environment_replaced=False,
    )

    await _run(runtime, _execution())

    snapshot = resolver.snapshots[0]
    body = _namespace_recovery_body(snapshot)
    assert snapshot.current_state is not None
    assert body is not None
    assert re.search(r"Step \d+", body) is None
    assert snapshot.current_state.form is StateSegmentForm.FULL
    assert snapshot.current_state.full_reason is FullStateReason.INTERRUPTED_NAMESPACE


@pytest.mark.anyio
async def test_an_exact_restore_of_an_earlier_head_names_that_snapshot() -> None:
    """An exact restore still states the snapshot when the later Step was replaced."""

    state = interrupted_after_published_head()
    head = state.namespace_head
    assert head is not None
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    sandbox = _Sandbox(
        events,
        observation=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(
                AgentDataPlaneVariable(
                    public_path="marker",
                    value_type="str",
                    bounded_value_excerpt='"kept"',
                    estimated_bytes=16,
                ),
            ),
            variable_memory_total_bytes=16,
        ),
    )
    runtime = _runtime_for(state, resolver, sandbox)
    terminal_id = head.generation.step_terminal_message_id
    await runtime.restore_namespace(
        _published_generation(),
        terminal_id,
        expected_step_terminal_message_id=terminal_id,
        environment_replaced=False,
    )

    await _run(runtime, _execution())

    snapshot = resolver.snapshots[0]
    body = _namespace_recovery_body(snapshot)
    assert snapshot.current_state is not None
    assert body is not None
    assert f"Step {int(state.step(head.step_id).seq)}" in body
    assert snapshot.current_state.form is StateSegmentForm.FULL
    assert snapshot.current_state.full_reason is FullStateReason.INTERRUPTED_NAMESPACE
    variables = next(
        section
        for section in snapshot.current_state.sections
        if section.kind is AgentDataPlaneSectionKind.VARIABLES
    )
    assert "marker" in variables.body


@pytest.mark.anyio
async def test_an_exact_restore_without_a_replacement_adds_no_recovery() -> None:
    events: list[str] = []
    resolver = _InputResolver(_completion(), events)
    runtime = _runtime_for(state_with_active_step(), resolver, _Sandbox(events))
    terminal_id = MessageId("step-terminal-1")
    await runtime.restore_namespace(
        _published_generation(),
        terminal_id,
        expected_step_terminal_message_id=terminal_id,
        environment_replaced=False,
    )

    await _run(runtime, _execution())

    assert _namespace_recovery_body(resolver.snapshots[0]) is None
