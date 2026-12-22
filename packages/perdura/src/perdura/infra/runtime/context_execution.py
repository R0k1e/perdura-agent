"""Structured native Context/Run execution over canonical committed current state."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Protocol

import anyio
from anyio import to_thread
from anyio.abc import TaskGroup, TaskStatus
from loguru import logger
from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.canonical_code import parse_agent_code
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    TranscriptPresentation,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    event_task_argument,
)
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    provider_stop_marked,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import (
    ContextChangeSubscription,
    ContextLogAdvanceSubscription,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_step_admission import StepAdmissionReplanRequired
from perdura.app.im_setup_restart import is_code_setup_call
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    context_store_root,
)
from perdura.infra.runtime.code_residency_pool import CodeResidencyPool
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ObserverRestartPolicy,
)
from perdura.infra.runtime.context_supervisor import ContextActorArtifacts
from perdura.infra.runtime.execution.code_run_sandbox import code_run_peer_loss_detail
from perdura.infra.runtime.execution.run_step_report import run_step_exit_command
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.run_residency_capacity import RunResidencyCapacity
from perdura.infra.runtime.sandbox.code_run_protocol import read_code_run_positions
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.ref import ActorCaller, actor_caller
from perdura.kernel.config import ExecutionConfig, ResidencyConfig
from perdura.kernel.context.carried_steps import (
    CARRY_STEPS,
    CarrySteps,
    steps_to_carry,
)
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    CLAIM_CODE_RUN,
    REMIND_CODE_RUN,
    SETTLE_CODE_RUN,
    SUBMIT_CODE_RUN,
    CancelCodeRun,
    ClaimCodeRun,
    CodeRunCancelRequested,
    RemindCodeRun,
    SettleCodeRun,
    SubmitCodeRun,
    code_run_settlement_command_id,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_GOAL_CHANGED,
    CodeRunClaim,
    CodeRunLimit,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStillRunning,
    CodeRunStopPoint,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceExecution,
    InferencePhase,
    code_run_id_forms,
    event_code_command_id,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.pending_firings import (
    EventFiringDispatchRefused,
    dispatchable_firings,
)
from perdura.kernel.context.events.registration import (
    action_program,
    cancelled_commands_program,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.inference_reading import controlled_inference
from perdura.kernel.context.operation_source import (
    calls_left_by_code,
    outlived_its_code,
)
from perdura.kernel.context.python_value_retention import (
    code_run_result_refs,
    retained_python_value_refs,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.unread_configuration import (
    StoredRunConfigurationInvalid,
    configuration_digest,
)
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    RunRebindAuthority,
)
from perdura.kernel.execution.execution_identity import (
    derive_step_terminal_message_id,
)
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    ErrorCategory,
    StepErroredExit,
    StepFailedExit,
)
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueGraph,
)
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
    error_category,
    is_dead_residency_error,
)
from perdura.kernel.execution.step_cancellation import cancelled_step_report
from perdura.kernel.execution.step_interruption import (
    StepExecutionEvidence,
    StepInterruptedByHostStop,
    derive_step_execution_evidence,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.commands import (
    CancelRun,
    FailRun,
    PauseRun,
    StartRun,
    StartStep,
)
from perdura.kernel.run.continuation import RunContinuation
from perdura.kernel.run.continuation_planner import (
    CurrentStateRunContinuationPlanner,
    RunAdmissionFailure,
)
from perdura.kernel.run.definitions import (
    CANCEL_RUN,
    FAIL_RUN,
    PAUSE_RUN,
    START_RUN,
    START_STEP,
)
from perdura.kernel.run.directive_builder import (
    RetainedFrontForStep,
    RunStepProjection,
    prepare_step,
)
from perdura.kernel.run.failure import (
    InferenceRequestFailed,
    RunFailure,
    RunFailureClaimOrigin,
    RunPluginsUnavailable,
)
from perdura.kernel.run.fault_policy import (
    RunChildFaultStage,
    build_continuation_failure_command,
    build_pre_step_failure_command,
    build_unrecorded_step_exit_failure_command,
    run_child_fault,
)
from perdura.kernel.run.generation_recovery import (
    namespace_lineage,
    retained_generation_references,
)
from perdura.kernel.run.interrupted_step_recovery import (
    cancel_unstarted_operations,
    plan_interrupted_step_recovery,
)
from perdura.kernel.run.models import MUTATING_RUN_PHASES, SETTLED_RUN_PHASES, RunRecord
from perdura.kernel.run.runtime_projection import (
    calling_request,
    code_run_security,
    instance_flags,
    limit_beside_running_code,
    narrower_sandbox,
    run_activation,
    run_rebind_authority,
    same_runtime_binding,
    submitting_request,
    with_run_security,
)
from perdura.kernel.syscall.interrupted_operation_recovery import (
    InterruptedOperationRecovery,
    cancel_unstarted_call,
    settle_interrupted_operation,
)
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)
from returns.result import Failure, Result, Success

# Each pass rereads the Context, so only edits racing every pass exhaust it.
_STEP_PREPARATION_ATTEMPTS = 8
# The Agent reads this as the cause of what could not go on.
_FLAGS_LOST = (
    "The stored settings of its request cannot be read, so what it may do is unknown"
)
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-execution"),
)


class ExecutionContexts(Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...
    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...
    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    async def current(self, context_id: ContextId) -> ContextState: ...
    async def request_close_reconciliation(self, context_id: ContextId) -> None: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...
    def subscribe_changes(self) -> ContextChangeSubscription: ...
    def artifacts_for(self, context_id: ContextId) -> ContextActorArtifacts: ...
    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ExecutionConfigurations(Protocol):
    async def runtime_file_authority(
        self, context_id: ContextId
    ) -> tuple[ContextState, CurrentFilePolicy]: ...

    async def runtime_file_policy(self, state: ContextState) -> CurrentFilePolicy: ...

    async def require_context_access(self, context_id: ContextId) -> None: ...

    async def prepare_configuration(self, configuration: ResolvedContext) -> None: ...

    async def run_with_configuration(self, run: RunRecord) -> RunRecord: ...

    async def inference_execution(
        self, state: ContextState, inference_id: OperationId
    ) -> InferenceExecution: ...


class RunRuntimeFactory(Protocol):
    def __call__(
        self, *, activation: RunActivation, filesystem: ContextFilesystemProjection
    ) -> AbstractAsyncContextManager[PythonRuntimeActor]: ...


# How long a cancelled CodeRun may take to end in its process before the Host
# abandons it and closes the process.
_CODE_CANCEL_GRACE_SECONDS = 10.0
_CODE_CONTEXT_CLOSING = "The Context is closing"


@dataclass
class _RunningCode:
    claim: CodeRunClaim
    control_revision: int
    policy: CurrentFilePolicy
    security: RequestFlags
    execute: ExecuteCodeRun
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    cancel_requested: anyio.Event = field(default_factory=anyio.Event)
    cancellation_detail: str | None = None

    def cancel(self, detail: str) -> None:
        if self.cancellation_detail is None:
            self.cancellation_detail = detail
            self.cancel_requested.set()


class SettleCodeRunCallback(Protocol):
    """Commit one settlement, with the namespace it left when it committed one."""

    async def __call__(
        self,
        settlement: CodeRunSettlement,
        *,
        namespace: AgentDataPlaneNamespaceObservation | None = None,
    ) -> None: ...


class ExecuteCodeRun(Protocol):
    """The CodeRuns of one resident process."""

    async def __call__(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        settle: SettleCodeRunCallback,
    ) -> CodeRunSettlement: ...

    async def cancel(self, claim: CodeRunClaim) -> None: ...

    def stop_points(self) -> dict[str, CodeRunStopPoint]: ...

    async def is_current(self, state: ContextState) -> bool:
        """Whether a process started now would have the same Tools and time zone."""
        ...

    async def close_sessions(self) -> None:
        """Close every shell, browser and MCP session the Context's code opened."""
        ...


class CodeRunRuntimeFactory(Protocol):
    def __call__(
        self, first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AbstractAsyncContextManager[ExecuteCodeRun]: ...


class CodeRunHandleWork(Protocol):
    """The Handle Operations code started, which outlive its CodeRun and process."""

    def owns(self, context_id: ContextId, operation_id: OperationId) -> bool: ...

    async def release_context(self, context_id: ContextId) -> None: ...


class ContinueCodeCalls(Protocol):
    """Finish the calls of ended code that a person decided on."""

    async def __call__(self, context_id: ContextId) -> None: ...


class ExecuteContextInference(Protocol):
    async def __call__(
        self, state: ContextState, execution: InferenceExecution
    ) -> None: ...


class RunFilesystemResolver(Protocol):
    async def __call__(self, *, run: RunRecord) -> ContextFilesystemProjection: ...


class RunOpeningFactsResolver(Protocol):
    async def __call__(
        self,
        *,
        run: RunRecord,
        filesystem: ContextFilesystemProjection,
    ) -> RunOpeningFacts: ...


class RunProjectionFactory(Protocol):
    def __call__(self, *, run: RunRecord) -> RunStepProjection: ...


class RunContinuationPlannerFactory(Protocol):
    def __call__(
        self, *, context_id: ContextId
    ) -> CurrentStateRunContinuationPlanner: ...


class RunCompletion(Protocol):
    async def __call__(self, run: RunRecord) -> None: ...


class AdmitRunStep(Protocol):
    async def __call__(
        self,
        command: Command,
        *,
        replan: Callable[[ContextState], StartStep] | None = None,
    ) -> AppendReceipt: ...


@dataclass
class _ResidentRun:
    authority: RunRebindAuthority
    filesystem: ContextFilesystemProjection
    ready: anyio.Event = field(default_factory=anyio.Event)
    stop: anyio.Event = field(default_factory=anyio.Event)
    done: anyio.Event = field(default_factory=anyio.Event)
    actor: PythonRuntimeActor | None = None
    scope: anyio.CancelScope | None = None
    fault: Exception | None = None
    cleanup_fault: Exception | None = None


@dataclass
class _ExecutionResourceRelease:
    outcome: Result[None, BaseException] | None = None


def _log_run_failure(run: RunRecord) -> None:
    """One Host log record for a run that settled as failed."""

    error = run.error
    origin = run.failure_claim_origin
    failure = {
        "origin": None if origin is None else origin.value,
        "category": None if error is None else error.category.value,
        "summary": None if error is None else error.developer.summary,
    }
    level = (
        "WARNING"
        if origin
        in {RunFailureClaimOrigin.AGENT_CLAIMED, RunFailureClaimOrigin.SYSTEM_LIMIT}
        else "ERROR"
    )
    with logger.contextualize(
        context_id=run.invocation.context_id, run_id=run.invocation.run_id
    ):
        logger.bind(run_failure=failure).log(
            level,
            "[context-execution] run failed origin={} category={} summary={}",
            failure["origin"],
            failure["category"],
            failure["summary"],
        )


async def _receive_unless(
    subscription: ContextLogAdvanceSubscription, stop: anyio.Event
) -> None:
    """Wait for the next log advance, or until `stop` is set."""

    async with anyio.create_task_group() as waiting:

        async def watch() -> None:
            await stop.wait()
            waiting.cancel_scope.cancel()

        waiting.start_soon(watch)
        await subscription.receive()
        waiting.cancel_scope.cancel()


class ContextRunLoop:
    """One native Context's volatile execution owner; durable state stays in its Actor."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        contexts: ExecutionContexts,
        configurations: ExecutionConfigurations,
        runtime_factory: RunRuntimeFactory,
        filesystem: RunFilesystemResolver,
        projection_factory: RunProjectionFactory,
        continuation_planner: CurrentStateRunContinuationPlanner,
        retained_front: RetainedFrontForStep,
        opening_facts: RunOpeningFactsResolver,
        complete_run: RunCompletion,
        step_admission: AdmitRunStep,
        instance_root: Path,
        clock: Callable[[], OccurredAt],
        execution_config: ExecutionConfig,
        residency_config: ResidencyConfig,
        residency_capacity: RunResidencyCapacity,
        code_capacity: CodeResidencyPool,
        operation_recovery: InterruptedOperationRecovery = settle_interrupted_operation,
        code_runtime_factory: CodeRunRuntimeFactory | None = None,
        code_work: CodeRunHandleWork | None = None,
        continue_code_calls: ContinueCodeCalls | None = None,
        execute_inference: ExecuteContextInference | None = None,
        transcript_presentation: TranscriptPresentation = (
            TranscriptPresentation.STATE_PROJECTING
        ),
    ) -> None:
        self.context_id = context_id
        self._contexts = contexts
        self._configurations = configurations
        self._runtime_factory = runtime_factory
        self._filesystem_resolver = filesystem
        self._projection_factory = projection_factory
        self._planner = continuation_planner
        self._retained_front = retained_front
        self._opening_facts = opening_facts
        self._complete_run = complete_run
        self._step_admission = step_admission
        self._instance_root = instance_root
        self._generations = FilesystemNamespaceGenerationStore(instance_root)
        self._clock = clock
        self._execution = execution_config
        self._residency = residency_config
        self._residency_capacity = residency_capacity
        self._code_capacity = code_capacity
        self._operation_recovery = operation_recovery
        self._code_runtime_factory = code_runtime_factory
        self._code_work = code_work
        self._continue_code_calls = continue_code_calls
        self._execute_inference = execute_inference
        self._transcript_presentation = transcript_presentation
        self._wake_send, self._wake_receive = anyio.create_memory_object_stream[None](1)
        self._unsubscribe_capacity = self._residency_capacity.subscribe(self._wake)
        self._resident: _ResidentRun | None = None
        self._leases: set[RunId] = set()
        self._resident_lock = anyio.Lock()
        self._code_value_lock = anyio.Lock()
        self._code_observation_lock = anyio.Lock()
        self._code_running: dict[MessageId, _RunningCode] = {}
        self._code_ended = anyio.Event()
        self._code_residency_broken = False
        self._dispatching: MessageId | None = None
        self._inference_dispatch: tuple[OperationId, anyio.CancelScope] | None = None
        self._refused_command: CommandId | None = None
        self._consecutive_refusals = 0
        self._stopping = False
        # Reconciliation takes the admission hold, so a stop requested by that
        # hold's owner abandons it instead of waiting on itself.
        self._abandon_reconcile = False
        self._reconcile_scope: anyio.CancelScope | None = None
        # Admission is not a Step. Stop cancels only this wait.
        self._admission_scope: anyio.CancelScope | None = None
        self._done = anyio.Event()
        # Runs this loop has seen unsettled; a failure is logged once, when one
        # of them is first seen failed, and never for a run that was already.
        self._unsettled_runs: set[RunId] = set()
        # Values are pruned once after the loop starts and after each settlement.
        self._values_unpruned = True
        self.resource_release = _ExecutionResourceRelease()
        self._group: TaskGroup | None = None

    def _wake(self) -> None:
        try:
            self._wake_send.send_nowait(None)
        except anyio.WouldBlock:
            pass

    def _residency_key(self, run_id: RunId) -> tuple[ContextId, RunId]:
        return self.context_id, run_id

    async def _reserve_residency(self, run_id: RunId) -> bool:
        acquired = await self._residency_capacity.reserve(self._residency_key(run_id))
        if acquired:
            self._leases.add(run_id)
        return acquired

    async def _release_residency(self, run_id: RunId) -> None:
        await self._residency_capacity.release(self._residency_key(run_id))
        self._leases.discard(run_id)

    async def _release_all_residencies(self) -> None:
        for run_id in tuple(self._leases):
            await self._release_residency(run_id)

    async def _filesystem(self, run: RunRecord) -> ContextFilesystemProjection:
        projection = await self._filesystem_resolver(run=run)
        if (projection.context_id, projection.run_id) != (
            self.context_id,
            run.invocation.run_id,
        ):
            raise ValueError("Run filesystem belongs to another execution")
        return projection

    async def _snapshot(self) -> ContextState:
        state = await self._contexts.snapshot(self.context_id)
        if state.record.context_id != self.context_id:
            raise ValueError("Run execution snapshot belongs to another Context")
        return state

    async def _supervised_state(self) -> ContextState:
        """What supervision reads: current state while nothing runs.

        A Context with an unsettled Run or an active Step loads its history;
        a settled one is supervised from current state, and the maintenance
        that needs history waits until the history is loaded.
        """
        state = await self._contexts.current(self.context_id)
        if state.record.context_id != self.context_id:
            raise ValueError("Run execution snapshot belongs to another Context")
        if isinstance(state, CurrentContextState) and (
            state.open_runs()
            or state.has_active_step()
            or state.code_runs.active_inference() is not None
        ):
            return await self._snapshot()
        return state

    async def _submit(
        self,
        command: Command,
        *,
        replan: Callable[[ContextState], StartStep] | None = None,
    ) -> AppendReceipt:
        if isinstance(command.data, StartStep):
            return await self._step_admission(command, replan=replan)
        return await self._contexts.submit(
            self.context_id,
            command,
            deadline=create_local_deadline(self._execution.settlement_timeout_seconds),
        )

    async def _submit_retry(
        self, command: Command, *, required_message_id: MessageId | None = None
    ) -> AppendReceipt:
        first_error: Exception | None = None
        for _ in range(self._execution.max_kernel_recovery_attempts + 1):
            try:
                receipt = await self._submit(command)
                if (
                    required_message_id is not None
                    and receipt.message_ids.count(required_message_id) != 1
                ):
                    raise ValueError(
                        "Run receipt requires its exact canonical terminal Message once"
                    )
                return receipt
            except Exception as error:
                if first_error is None:
                    first_error = error
        if first_error is None:
            raise RuntimeError("Run command retry budget did not execute")
        raise first_error

    def _anchor(self, run: RunRecord) -> MessageId:
        anchor = run.transition_message_id or run.admitted_message_id
        if anchor is None:
            raise ValueError(
                "Execution requires its canonical Run admission or transition"
            )
        return anchor

    async def _terminate_inference(
        self,
        admission: InferenceAdmission,
        phase: InferencePhase,
        *,
        anchor: MessageId,
        occurred_at: OccurredAt,
        failure: RunFailure | None = None,
    ) -> None:
        command_id = derive_downstream_command_id(anchor, TERMINATE_INFERENCE)
        await self._submit_retry(
            Command(
                command_id=command_id,
                name=TERMINATE_INFERENCE,
                data=TerminateInference(
                    context_id=self.context_id,
                    inference_id=admission.origin.operation_id,
                    phase=phase,
                    failure=failure,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                    source=_SOURCE,
                ),
            )
        )

    async def _fail_inference(
        self, admission: InferenceAdmission, error: Exception
    ) -> None:
        current = await self._contexts.current(self.context_id)
        active = current.code_runs.active_inference()
        if (
            active is None
            or active.origin.operation_id != admission.origin.operation_id
        ):
            return
        request = error if isinstance(error, InferenceRequestFailed) else None
        failure = RunFailure(
            category=error_category(error),
            developer=DeveloperDiagnostic(summary=str(error)),
            agent_sentence=stated_text_sentence(
                None, str(error), FailureClause.DID_NOT_COMPLETE, subject="This Agent"
            )
            if request is None
            else request.agent_sentence,
            exit_code=1,
            model_failure=None if request is None else request.model_failure,
            limit=None if request is None else request.limit,
        )
        await self._terminate_inference(
            admission,
            InferencePhase.FAILED,
            anchor=admission.admission_message_id,
            occurred_at=self._clock(),
            failure=failure,
        )

    async def _fail_run(self, run: RunRecord) -> None:
        command_id = derive_downstream_command_id(self._anchor(run), FAIL_RUN)
        await self._submit_retry(
            Command(
                command_id=command_id,
                name=FAIL_RUN,
                data=FailRun(
                    context_id=self.context_id,
                    run_id=run.invocation.run_id,
                    error=RunFailure(
                        category=ErrorCategory.SANDBOX_FAILED,
                        developer=DeveloperDiagnostic(
                            summary="Execution stopped before it finished"
                        ),
                        agent_sentence=stated_text_sentence(
                            None,
                            "Execution stopped before it finished",
                            FailureClause.DID_NOT_COMPLETE,
                            subject="This Agent",
                        ),
                        exit_code=1,
                    ),
                    origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                    execution_evidence=derive_step_execution_evidence(
                        (), decision=None, outcome_unknown_operation_ids=()
                    ),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=_SOURCE,
                ),
            )
        )

    async def _fail(
        self,
        run: RunRecord,
        error: Exception,
        *,
        directive: ExecuteCommittedStep | None = None,
        refused: tuple[Command, int] | None = None,
    ) -> None:
        state = await self._snapshot()
        current = state.run(run.invocation.run_id)
        if current.phase in SETTLED_RUN_PHASES:
            return
        if directive is not None and state.step(directive.step_id).terminal is not None:
            return
        active = state.active_step(current.invocation.run_id)
        operations = (
            () if active is None else state.operations.submitted_by_step(active.step_id)
        )
        evidence = derive_step_execution_evidence(
            operations,
            decision=None
            if active is None
            else state.operations.decision_of(active.step_id),
            outcome_unknown_operation_ids=(
                operation.operation_id
                for operation in operations
                if operation.phase is not OperationPhase.SETTLED
            ),
        )
        if refused is not None and active is None:
            await self._submit_retry(
                build_continuation_failure_command(
                    refused_command_id=refused[0].command_id,
                    occurred_at=self._clock(),
                    consecutive_refusals=refused[1],
                    context_id=self.context_id,
                    run_id=current.invocation.run_id,
                    category=error_category(error),
                    error_type=type(error).__name__,
                    reason=str(error),
                    execution_evidence=evidence,
                )
            )
            return
        if current.attempt is None:
            command_id = derive_downstream_command_id(self._anchor(current), FAIL_RUN)
            request = error if isinstance(error, InferenceRequestFailed) else None
            limit = None if request is None else request.limit
            await self._submit_retry(
                Command(
                    command_id=command_id,
                    name=FAIL_RUN,
                    data=FailRun(
                        context_id=self.context_id,
                        run_id=current.invocation.run_id,
                        error=RunFailure(
                            category=error_category(error),
                            developer=DeveloperDiagnostic(summary=str(error)),
                            agent_sentence=stated_text_sentence(
                                None,
                                str(error),
                                FailureClause.DID_NOT_COMPLETE,
                                subject="This Agent",
                            )
                            if request is None
                            else request.agent_sentence,
                            exit_code=1,
                            model_failure=None
                            if request is None
                            else request.model_failure,
                            limit=limit,
                        ),
                        origin=RunFailureClaimOrigin.SYSTEM_TERMINAL
                        if limit is None
                        else RunFailureClaimOrigin.SYSTEM_LIMIT,
                        execution_evidence=evidence,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=_SOURCE,
                    ),
                )
            )
            return
        fault = run_child_fault(
            context_id=self.context_id,
            run_id=current.invocation.run_id,
            attempt=current.attempt,
            stage=RunChildFaultStage.DISPATCH,
            error=error,
            step_started_message_id=None
            if active is None
            else active.started_message_id,
        )
        if directive is not None or active is not None:
            if directive is not None:
                started_message_id, step_id = (
                    directive.step_started_message_id,
                    directive.step_id,
                )
            elif active is not None:
                started_message_id, step_id = active.started_message_id, active.step_id
            else:
                raise RuntimeError("Step failure requires its exact active Step")
            command = build_unrecorded_step_exit_failure_command(
                step_started_message_id=started_message_id,
                step_id=step_id,
                # Preparation errors escape before the dispatch retry loop.
                attempts=(
                    1
                    if directive is None
                    else self._execution.max_kernel_recovery_attempts + 1
                ),
                occurred_at=self._clock(),
                fault=fault,
                execution_evidence=evidence,
            )
        else:
            command = build_pre_step_failure_command(
                anchor_message_id=self._anchor(current),
                occurred_at=self._clock(),
                fault=fault,
                execution_evidence=evidence,
            )
        await self._submit_retry(command)

    async def _continue(
        self,
        run: RunRecord,
        command: Command,
        *,
        replan: Callable[[ContextState], StartStep] | None = None,
    ) -> None:
        submitted = command

        def freeze(current: ContextState) -> StartStep:
            nonlocal submitted
            if replan is None:
                raise ValueError("Step replanning requires its actual planner")
            data = replan(current)
            submitted = command.model_copy(update={"data": data})
            return data

        try:
            await self._submit(command, replan=None if replan is None else freeze)
        except StepAdmissionReplanRequired:
            self._wake()
            return
        except Exception as error:
            committed = await self._contexts.read_command_receipt(
                self.context_id, submitted.command_id
            )
            if committed is not None:
                # A committed command keeps its original intent. The Actor
                # still checks its fingerprint when the lost reply is retried.
                await self._submit_retry(submitted)
            else:
                if self._refused_command != command.command_id:
                    self._refused_command = command.command_id
                    self._consecutive_refusals = 0
                self._consecutive_refusals += 1
                if (
                    self._consecutive_refusals
                    >= self._execution.max_code_runs_without_progress
                ):
                    await self._fail(
                        run, error, refused=(command, self._consecutive_refusals)
                    )
                else:
                    # No fact advanced the subscription. Recover immediately
                    # by deriving from the next current-state snapshot.
                    self._wake()
                return
        self._refused_command = None
        self._consecutive_refusals = 0

    async def _require_admission(self) -> bool:
        """Return whether this loop may still admit work.

        The wait is not a Step. Cancelling it on stop keeps a hook that never
        returns from spending ``cancellation_escalation_seconds``, which bounds
        only a Step that is already dispatching.
        """

        if self._stopping:
            return False
        with anyio.CancelScope() as admission:
            self._admission_scope = admission
            try:
                if self._stopping:
                    admission.cancel()
                await self._configurations.require_context_access(self.context_id)
            finally:
                self._admission_scope = None
        return not self._stopping

    async def _prepare_plugins(self, run: RunRecord) -> None:
        """Load the Plugins this Run is pinned to, or state why it cannot go on."""

        try:
            await self._configurations.prepare_configuration(run.configuration)
        except (LookupError, ValueError) as error:
            raise RunPluginsUnavailable(
                f"The Plugins of this Run could not be loaded: {error}"
            ) from error

    async def _start(self, run: RunRecord) -> None:
        if not await self._require_admission():
            return
        filesystem = await self._filesystem(run)
        make_directories(filesystem.workdir)
        first_admission = run.attempt is None
        facts = (
            await self._opening_facts(run=run, filesystem=filesystem)
            if first_admission
            else None
        )
        command_id = derive_downstream_command_id(self._anchor(run), START_RUN)
        await self._continue(
            run,
            Command(
                command_id=command_id,
                name=START_RUN,
                data=StartRun(
                    context_id=self.context_id,
                    run_id=run.invocation.run_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=_SOURCE,
                    opening_facts=facts,
                    opening_brief_message_ids=(
                        opening_brief_message_ids(command_id)
                        if first_admission
                        else None
                    ),
                ),
            ),
        )

    async def _serve_resident(self, child: _ResidentRun) -> None:
        activated = False
        try:
            with anyio.CancelScope() as scope:
                child.scope = scope
                state, file_policy = await self._configurations.runtime_file_authority(
                    self.context_id
                )
                current = state.run(child.authority.run.invocation.run_id)
                authority = run_rebind_authority(
                    state, current, file_policy=file_policy
                )
                active = state.active_step(current.invocation.run_id)
                if (
                    active is None
                    or active.attempt != child.authority.attempt
                    or authority.attempt != child.authority.attempt
                    or current.phase
                    not in {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
                ):
                    raise ValueError(
                        "Runtime construction requires its actual committed active Step"
                    )
                child.authority = authority
                activation = run_activation(
                    state,
                    authority,
                    keep=self._residency.namespace_generation_keep,
                    file_policy=file_policy,
                )
                async with self._runtime_factory(
                    activation=activation, filesystem=child.filesystem
                ) as actor:
                    child.actor = actor
                    activated = True
                    child.ready.set()
                    await child.stop.wait()
        except Exception as error:
            if activated:
                child.cleanup_fault = error
            else:
                child.fault = error
        finally:
            child.actor = None
            child.ready.set()
            child.done.set()
            self._wake()

    async def _close_resident(self, *, hard: bool = False) -> None:
        async with self._resident_lock:
            run_id = (
                None
                if self._resident is None
                else self._resident.authority.run.invocation.run_id
            )
            try:
                await self._close_resident_held(hard=hard)
            finally:
                if run_id is not None:
                    await self._release_residency(run_id)

    async def _close_resident_held(self, *, hard: bool = False) -> None:
        child = self._resident
        if child is None:
            return
        if hard and child.scope is not None:
            child.scope.cancel()
        child.stop.set()
        await child.done.wait()
        if child.cleanup_fault is not None:
            raise child.cleanup_fault
        self._resident = None

    async def _ensure_resident(
        self,
        run: RunRecord,
        filesystem: ContextFilesystemProjection,
    ) -> _ResidentRun:
        async with self._resident_lock:
            current, file_policy = await self._configurations.runtime_file_authority(
                self.context_id
            )
            current_run = current.run(run.invocation.run_id)
            authority = run_rebind_authority(
                current, current_run, file_policy=file_policy
            )
            child = self._resident
            if child is not None and (
                not same_runtime_binding(child.authority, authority)
                or child.filesystem != filesystem
            ):
                previous_run_id = child.authority.run.invocation.run_id
                await self._close_resident_held()
                await self._release_residency(previous_run_id)
                child = None
            if child is None:
                group = self._group
                if group is None:
                    raise RuntimeError("Context Run loop has no lifetime")
                child = _ResidentRun(authority=authority, filesystem=filesystem)
                self._resident = child
                group.start_soon(self._serve_resident, child)
            return child

    async def _cancel_before_execution(
        self, state: ContextState, run: RunRecord
    ) -> bool:
        report = cancelled_step_report(run)
        if report is None:
            return False
        step = state.active_step(run.invocation.run_id)
        if step is not None:
            await self._submit_retry(
                run_step_exit_command(
                    step, report, occurred_at=self._clock(), source=_SOURCE
                ),
                required_message_id=derive_step_terminal_message_id(
                    step.started_message_id
                ),
            )
        return True

    async def _end_interrupted_maintenance(self) -> None:
        """Fail a Maintenance inference the last stop cut off after an edit.

        Its staged revision is discarded whole, as any unfinished one is, and
        what asked for it stays recorded. Maintenance that staged nothing yet
        simply starts over.
        """

        state = await self._contexts.current(self.context_id)
        active = state.code_runs.active_inference()
        if (
            active is not None
            and active.maintenance
            and state.context_sections.staged_edits_of(
                active.origin.run_id, inference_id=active.origin.operation_id
            )
        ):
            await self._fail_inference(
                active,
                RuntimeError(
                    "The Host stopped during this Maintenance; its edits were discarded"
                ),
            )
        for run in state.runs:
            if (
                state.code_runs.admission_for_legacy_run(run.invocation.run_id)
                is not None
            ):
                continue
            if run.phase is RunPhase.QUEUED and state.context_sections.staged_edits_of(
                run.invocation.run_id
            ):
                await self._fail(
                    run,
                    RuntimeError(
                        "The Host stopped during this Maintenance; its edits were "
                        "discarded"
                    ),
                )

    async def _with_configuration_of(
        self, state: ContextState, run: RunRecord
    ) -> ContextState:
        """The state with the configuration of one Run, also an ended one, read.

        The Context's owner keeps what it read, so a later state holds it too.
        """

        read = await self._configurations.run_with_configuration(run)
        return state.with_read_configuration(read.configuration)

    async def _with_known_flags_of(
        self, state: ContextState, run_id: RunId | None
    ) -> ContextState:
        """The state with what states the flags of one Run, also an ended one.

        Only a Run admitted before Runs recorded their flags needs a read. One
        whose record is lost raises `StoredRunConfigurationInvalid`.
        """

        if run_id is None or (
            state.code_runs.admission_for_legacy_run(run_id) is not None
            or state.run(run_id).request_flags is not None
        ):
            return state
        return await self._with_configuration_of(state, state.run(run_id))

    async def _with_carried_steps(self, state: ContextState) -> ContextState:
        """The state whose context holds the work its Agent did in Steps.

        One Command carries it, so a stop leaves it undone or done.
        """

        through = steps_to_carry(state)
        if through is None:
            return state
        command_id = CommandId(
            derive_intent_digest(str(CARRY_STEPS), str(self.context_id), str(through))
        )
        await self._submit_retry(
            Command(
                command_id=command_id,
                name=CARRY_STEPS,
                data=CarrySteps(
                    through=through,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=_SOURCE,
                ),
            )
        )
        return await self._contexts.current(self.context_id)

    async def _dispatch_context_inference(
        self,
        execute: ExecuteContextInference,
        state: ContextState,
        execution: InferenceExecution,
    ) -> None:
        admission = execution.admission
        try:
            with anyio.CancelScope() as scope:
                self._inference_dispatch = (admission.origin.operation_id, scope)
                current = await self._contexts.current(self.context_id)
                active = current.code_runs.active_inference()
                if (
                    active is None
                    or active.origin.operation_id != admission.origin.operation_id
                ):
                    return
                try:
                    await execute(await self._with_carried_steps(state), execution)
                    current = await self._contexts.current(self.context_id)
                    active = current.code_runs.active_inference()
                    if (
                        active is not None
                        and active.origin.operation_id == admission.origin.operation_id
                    ):
                        raise ValueError(
                            "Inference returned without settling its admitted execution"
                        )
                except ProviderRequestStopped:
                    # A Host stop leaves the same admission queued. User controls
                    # have an actual terminal fact and cancel only this dispatch.
                    logger.info(
                        "[context-execution] host stop left a queued inference context_id={} inference_id={}",
                        self.context_id,
                        admission.origin.operation_id,
                    )
                except Exception as error:
                    await self._fail_inference(admission, error)
        finally:
            self._inference_dispatch = None
            self._dispatching = None
            self._wake()

    async def _dispatch(
        self,
        state: ContextState,
        run: RunRecord,
    ) -> None:
        step = state.active_step(run.invocation.run_id)
        with actor_caller(
            ActorCaller(
                context_id=self.context_id,
                step_id=None if step is None else step.step_id,
                operation_id=run.invocation.operation_id,
            )
        ):
            await self._dispatch_step(state, run)

    async def _dispatch_step(self, state: ContextState, run: RunRecord) -> None:
        directive: ExecuteCommittedStep | None = None
        try:
            subscription = self._contexts.subscribe(self.context_id)
            try:
                while True:
                    state = await self._snapshot()
                    run = state.run(run.invocation.run_id)
                    if run.phase in SETTLED_RUN_PHASES:
                        return
                    if await self._cancel_before_execution(state, run):
                        return
                    if state.record.lifecycle is not ContextLifecycle.OPEN:
                        await subscription.receive()
                        continue
                    try:
                        if not await self._require_admission():
                            return
                    except PermissionError:
                        current = await self._snapshot()
                        if current.record.lifecycle is not ContextLifecycle.OPEN:
                            continue
                        raise
                    break
            finally:
                await subscription.aclose()
            step = state.active_step(run.invocation.run_id)
            if step is None:
                raise ValueError("Dispatch requires an actual committed active Step")
            # An operator may edit this Context's declarations while the Step
            # is being prepared. Its File policy is frozen from the same
            # snapshot as the Step, so a concurrent edit is prepared again from
            # the current record instead of failing the Run.
            await self._prepare_plugins(run)
            for preparation in range(_STEP_PREPARATION_ATTEMPTS):
                filesystem = await self._filesystem(run)
                current = await self._snapshot()
                current_run = current.run(run.invocation.run_id)
                current_step = current.active_step(run.invocation.run_id)
                if (
                    current.record.lifecycle is not ContextLifecycle.OPEN
                    or current_run.phase not in {RunPhase.RUNNING, RunPhase.PAUSING}
                    or current_step is None
                    or current_step.started_message_id != step.started_message_id
                ):
                    return
                state, run, step = current, current_run, current_step
                # The prompt names the model the previous Step's Run ran on.
                if position := int(step.seq):
                    previous = state.run(state.steps[position - 1].run_id)
                    try:
                        state = await self._with_configuration_of(state, previous)
                    except StoredRunConfigurationInvalid:
                        logger.exception(
                            "The model of the previous Run is unknown; run_id={}",
                            previous.invocation.run_id,
                        )
                        state = state.with_lost_configuration(
                            configuration_digest(previous.configuration)
                        )
                directive = await prepare_step(
                    state,
                    step,
                    message_definitions=self._contexts.artifacts_for(
                        self.context_id
                    ).message_definitions,
                    projection=self._projection_factory(run=run),
                    filesystem=filesystem,
                    retained_front=self._retained_front,
                    transcript_presentation=self._transcript_presentation,
                )
                try:
                    child = await self._ensure_resident(run, filesystem)
                    break
                except ContextCommandRefused:
                    latest = await self._snapshot()
                    if (
                        latest.record == state.record
                        or preparation + 1 == _STEP_PREPARATION_ATTEMPTS
                    ):
                        raise
            else:
                raise RuntimeError("Step preparation retry budget did not execute")
            await child.ready.wait()
            if child.fault is not None:
                raise child.fault
            actor = child.actor
            if actor is None:
                raise RuntimeError("Run runtime disappeared before dispatch")
            current = await self._snapshot()
            if await self._cancel_before_execution(
                current, current.run(run.invocation.run_id)
            ):
                return
            operation_deadline = create_local_deadline(
                self._execution.runtime_operation_timeout_seconds
            )
            admission_deadline = LocalDeadline.idle_only()
            report = None
            first_error: Exception | None = None
            for _ in range(self._execution.max_kernel_recovery_attempts + 1):
                try:
                    report = await actor.ref.ask(
                        directive,
                        deadline=admission_deadline,
                        operation_deadline=operation_deadline,
                    )
                    break
                except StepInterruptedByHostStop:
                    raise
                except Exception as error:
                    if first_error is None:
                        first_error = error
            if report is None:
                if first_error is None:
                    raise RuntimeError("Run dispatch retry budget did not execute")
                raise first_error
            command = run_step_exit_command(
                step,
                report,
                occurred_at=actor.settled_at(directive.step_started_message_id),
                source=_SOURCE,
            )
            # The same frozen Command, including the settlement clock, survives a lost reply.
            await self._submit_retry(
                command,
                required_message_id=derive_step_terminal_message_id(
                    directive.step_started_message_id
                ),
            )
            if isinstance(
                report.exit, (StepFailedExit, StepErroredExit)
            ) and is_dead_residency_error(report.exit.error):
                await self._close_resident()
        except StepInterruptedByHostStop:
            # The Host stop ended this Step's model request. Its Step and
            # Run stay unsettled, and the next start recovers them as it
            # recovers a Step lost with its process.
            logger.info(
                "[context-execution] host stop left an interrupted Step "
                "context_id={} run_id={}",
                self.context_id,
                run.invocation.run_id,
            )
        except Exception as error:
            await self._fail(run, error, directive=directive)
            await self._close_resident(hard=True)
        finally:
            self._dispatching = None
            self._wake()

    async def _admit_step(self, state: ContextState, run: RunRecord) -> None:
        if not await self._require_admission():
            return
        filesystem = await self._filesystem(run)
        if self._resident is not None and self._resident.filesystem != filesystem:
            await self._close_resident()
        if not await self._reserve_residency(run.invocation.run_id):
            return
        state = await self._snapshot()
        run = state.run(run.invocation.run_id)
        if run.phase is not RunPhase.RUNNING or state.has_active_step():
            self._wake()
            return
        enabling_message_id = self._anchor(run)
        enabling_at = (
            run.transitioned_at
            if run.transition_message_id is not None
            else run.admitted_at
        )
        if enabling_at is None:
            raise ValueError(
                "Step admission requires its canonical enabling occurrence time"
            )
        plan = self._planner.plan(
            state, run, enabling_message_id=enabling_message_id, occurred_at=enabling_at
        )
        if isinstance(plan, RunContinuation):
            await self._continue(run, plan.command)
            return
        if isinstance(plan, RunAdmissionFailure):
            command_id = derive_downstream_command_id(enabling_message_id, FAIL_RUN)
            await self._continue(
                run,
                Command(
                    command_id=command_id,
                    name=FAIL_RUN,
                    data=FailRun(
                        context_id=self.context_id,
                        run_id=run.invocation.run_id,
                        error=plan.error,
                        origin=RunFailureClaimOrigin.SYSTEM_LIMIT,
                        execution_evidence=StepExecutionEvidence(
                            code_began=False, outcome_unknown_operation_ids=()
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=enabling_at,
                        source=_SOURCE,
                    ),
                ),
            )
            return
        command_id = derive_downstream_command_id(enabling_message_id, START_STEP)
        if run.attempt is None:
            raise ValueError("Step admission requires its exact Run attempt")

        def replan(current: ContextState) -> StartStep:
            current_run = current.run(run.invocation.run_id)
            if (
                current_run.phase is not RunPhase.RUNNING
                or current.has_active_step()
                or self._anchor(current_run) != enabling_message_id
                or current_run.attempt is None
            ):
                raise StepAdmissionReplanRequired()
            current_plan = self._planner.plan(
                current,
                current_run,
                enabling_message_id=enabling_message_id,
                occurred_at=enabling_at,
            )
            if isinstance(current_plan, (RunContinuation, RunAdmissionFailure)):
                raise StepAdmissionReplanRequired()
            return StartStep(
                context_id=self.context_id,
                run_id=current_run.invocation.run_id,
                step_id=StepId(derive_intent_digest("run.step", str(command_id))),
                seq=current.next_step_seq(),
                attempt=current_run.attempt,
                inbox_message_ids=current_plan.inbox_message_ids,
                wake_message_ids=current_plan.wake_message_ids,
                mode=current_plan.mode,
                retained_turn_window=current_plan.retained_turn_window,
                code_history_compaction=current_plan.code_history_compaction,
                message_id=derive_message_id(command_id, 0),
                occurred_at=enabling_at,
                source=_SOURCE,
            )

        await self._continue(
            run,
            Command(
                command_id=command_id,
                name=START_STEP,
                data=replan(state),
            ),
            replan=replan,
        )

    async def _request_controlled(self, state: ContextState) -> bool:
        """Ask the Run an operator controlled to pause or cancel, if still due."""

        record = state.record
        if (
            (
                record.control_execution_id is not None
                or record.control_inference_id is not None
            )
            and record.control_message_id is not None
            and record.control_occurred_at is not None
        ):
            admission = controlled_inference(state)
            if admission is not None and admission.lifecycle is not None:
                if (
                    admission.lifecycle.phase is InferencePhase.QUEUED
                    and record.control_action
                    in {ContextControlAction.PAUSE, ContextControlAction.CANCEL}
                ):
                    phase = (
                        InferencePhase.PAUSED
                        if record.control_action is ContextControlAction.PAUSE
                        else InferencePhase.CANCELLED
                    )
                    await self._terminate_inference(
                        admission,
                        phase,
                        anchor=record.control_message_id,
                        occurred_at=record.control_occurred_at,
                    )
                    return True
                return False
            if record.control_execution_id is None:
                return False
            controlled = state.run(record.control_execution_id)
            if controlled.phase in {
                RunPhase.QUEUED,
                RunPhase.RUNNING,
            } and record.control_action in {
                ContextControlAction.PAUSE,
                ContextControlAction.CANCEL,
            }:
                name = (
                    PAUSE_RUN
                    if record.control_action is ContextControlAction.PAUSE
                    else CANCEL_RUN
                )
                command_id = derive_downstream_command_id(
                    record.control_message_id, name
                )
                command_type = (
                    PauseRun
                    if record.control_action is ContextControlAction.PAUSE
                    else CancelRun
                )
                data = command_type(
                    context_id=self.context_id,
                    run_id=controlled.invocation.run_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=record.control_occurred_at,
                    source=_SOURCE,
                )
                await self._continue(
                    controlled, Command(command_id=command_id, name=name, data=data)
                )
                return True
        return False

    async def _end_step_runs(self) -> None:
        """End every Run whose Steps this Host does not go on with.

        Its interrupted Step is settled already. A Run that was working ends
        as stopped, which admits a replacement whose inference answers the
        same input; one asked to pause or to cancel ends as it was asked to.
        Each part repeats after a stop until the Run has ended.
        """

        for run in (await self._snapshot()).runs:
            if run.phase is RunPhase.RUNNING:
                await self._fail_run(run)
            elif run.phase is RunPhase.PAUSING:
                command_id = derive_downstream_command_id(self._anchor(run), PAUSE_RUN)
                await self._submit_retry(
                    Command(
                        command_id=command_id,
                        name=PAUSE_RUN,
                        data=PauseRun(
                            context_id=self.context_id,
                            run_id=run.invocation.run_id,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._clock(),
                            source=_SOURCE,
                        ),
                    )
                )
            elif run.phase is RunPhase.CANCELLING:
                await self._cancel_now(run)

    async def _reconcile(self, state: ContextState) -> float | None:
        active = state.code_runs.active_inference()
        if self._inference_dispatch is not None:
            dispatched, scope = self._inference_dispatch
            if active is None or active.origin.operation_id != dispatched:
                scope.cancel()
        if (
            active is not None
            and active.goal_revision != state.code_runs.goal_revision.value
        ):
            # Retained metadata changes before atomic native control can leave a
            # queued admission tied to the previous goal.
            await self._terminate_inference(
                active,
                InferencePhase.CANCELLED,
                anchor=active.admission_message_id,
                occurred_at=self._clock(),
            )
            return None
        if await self._request_controlled(state):
            return None
        # A publishing executor may have written its generation before committing
        # the terminal fact. Reclaim only between dispatches and closed Steps.
        # Generation retention and value pruning read history: a settled
        # Context supervised from current state does them once its history
        # is loaded for another reason.
        if self._dispatching is None and not isinstance(state, CurrentContextState):
            async with self._code_value_lock:
                current = await self._contexts.current(self.context_id)
                if (
                    self._dispatching is None
                    and not isinstance(current, CurrentContextState)
                    and not current.has_active_step()
                    and not current.code_runs.running
                ):
                    keep = self._residency.namespace_generation_keep
                    self._generations.retain_lineage(
                        self.context_id, namespace_lineage(current, keep)
                    )
                    self._generations.remove_orphans(
                        self.context_id, retained_generation_references(current, keep)
                    )
            await self._prune_values(state)
        for run in state.runs:
            if (
                state.code_runs.admission_for_legacy_run(run.invocation.run_id)
                is not None
            ):
                continue
            if run.phase not in SETTLED_RUN_PHASES:
                self._unsettled_runs.add(run.invocation.run_id)
                continue
            if run.invocation.run_id in self._unsettled_runs:
                self._unsettled_runs.discard(run.invocation.run_id)
                self._values_unpruned = True
                if run.phase is RunPhase.FAILED:
                    _log_run_failure(run)
            if (
                self._resident is not None
                and self._resident.authority.run.invocation.run_id
                == run.invocation.run_id
            ):
                await self._close_resident(
                    hard=run.cancellation_mode is CancellationMode.HARD
                )
            await self._release_residency(run.invocation.run_id)
            await self._complete_run(run)
        # Completion may wait while the dispatched Step commits its terminal fact.
        state = await self._supervised_state()
        mutating = tuple(
            run
            for run in state.runs
            if run.phase in MUTATING_RUN_PHASES
            and state.code_runs.admission_for_legacy_run(run.invocation.run_id) is None
        )
        if len(mutating) > 1:
            raise ValueError("A Context owns at most one mutating Run")
        if self._dispatching is not None:
            return self._cancellation_remaining(mutating[0]) if mutating else None
        if self._stopping:
            return None
        active = state.code_runs.active_inference()
        if active is not None and not mutating:
            if state.record.lifecycle is not ContextLifecycle.OPEN:
                return None
            execute = self._execute_inference
            if execute is None:
                raise ValueError("An admitted Inference requires its native executor")
            try:
                execution = await self._configurations.inference_execution(
                    state, active.origin.operation_id
                )
            except (LookupError, ValueError) as error:
                await self._fail_inference(active, error)
                return None
            group = self._group
            if group is None:
                raise RuntimeError("Context inference has no lifetime")
            if self._stopping or provider_stop_marked():
                return None
            current = await self._supervised_state()
            selected = current.code_runs.active_inference()
            if (
                selected is None
                or selected.origin.operation_id != active.origin.operation_id
                or self._stopping
                or provider_stop_marked()
            ):
                return None
            self._dispatching = active.admission_message_id
            group.start_soon(
                self._dispatch_context_inference, execute, current, execution
            )
            return None
        if mutating and state.active_step(mutating[0].invocation.run_id) is not None:
            run = mutating[0]
            if (
                run.phase is not RunPhase.CANCELLING
                and not await self._reserve_residency(run.invocation.run_id)
            ):
                return None
            group = self._group
            if group is None:
                raise RuntimeError("Context Run loop has no lifetime")
            step = state.active_step(run.invocation.run_id)
            if step is None:
                raise ValueError("Dispatch requires its committed active Step")
            # No await between this admission and start_soon. A host stop marked
            # while residency was awaited must not schedule a new sandbox boot.
            # A Step whose boot already finished stays on stop()'s existing
            # escalation deadline, which covers its compute contract.
            if self._stopping or provider_stop_marked():
                return None
            self._dispatching = step.started_message_id
            group.start_soon(self._dispatch, state, run)
            return self._cancellation_remaining(run)
        if state.record.lifecycle is not ContextLifecycle.OPEN:
            if mutating and mutating[0].phase is RunPhase.CANCELLING:
                return await self._escalate_if_due(mutating[0])
            return None
        if not mutating:
            queued = tuple(
                run
                for run in state.runs
                if run.phase is RunPhase.QUEUED
                and state.code_runs.admission_for_legacy_run(run.invocation.run_id)
                is None
            )
            if queued:
                if len(queued) != 1:
                    raise ValueError("A Context admits one execution at a time")
                selected = queued[0]
                if self._execute_inference is not None:
                    await self._fail_run(selected)
                else:
                    try:
                        await self._prepare_plugins(selected)
                        await self._start(selected)
                    except Exception as error:
                        await self._fail(selected, error)
            return None
        run = mutating[0]
        if run.phase is RunPhase.CANCELLING:
            return await self._escalate_if_due(run)
        if run.phase is RunPhase.PAUSING:
            return None
        try:
            await self._prepare_plugins(run)
            await self._admit_step(state, run)
        except Exception as error:
            await self._fail(run, error)
        return None

    async def _prune_values(self, state: ContextState) -> None:
        """Delete values no committed record references, once per settlement.

        Only Steps this loop dispatches and the Context's unsettled Operations
        write a value before committing the record that references it, and an
        unactivated creation still reads its prepared input. While none of
        them can be in flight no live writer owns an unreferenced value.
        """

        if (
            not self._values_unpruned
            or state.has_active_step()
            or (
                state.record.creation_requires_activation
                and state.record.creation_message_id is None
            )
            or any(
                operation.phase is not OperationPhase.SETTLED
                for operation in state.operations.operations
            )
        ):
            return
        repository = FilesystemPythonValueRepository(
            context_store_root(self._instance_root, self.context_id)
        )
        self._values_unpruned = False
        try:
            async with self._code_value_lock:
                current = await self._contexts.current(self.context_id)
                if current.code_runs.running:
                    self._values_unpruned = True
                    return
                retained = retained_python_value_refs(state) | code_run_result_refs(
                    current
                )
                removed = await to_thread.run_sync(repository.prune, retained)
        except (OSError, PythonValueCorrupt) as error:
            # The store is left as found; the next settlement retries.
            logger.warning(
                "[context-execution] value prune failed context_id={} error={}: {}",
                self.context_id,
                type(error).__name__,
                error,
            )
            return
        if removed:
            logger.info(
                "[context-execution] pruned unreferenced values context_id={} count={}",
                self.context_id,
                len(removed),
            )

    def _cancellation_remaining(self, run: RunRecord) -> float | None:
        if run.phase is not RunPhase.CANCELLING:
            return None
        if run.transitioned_at is None:
            raise ValueError("Cancelling Run requires its canonical request time")
        return max(
            0.0,
            float(run.transitioned_at)
            + self._execution.cancellation_escalation_seconds
            - float(self._clock()),
        )

    async def _escalate_if_due(self, run: RunRecord) -> float | None:
        remaining = self._cancellation_remaining(run)
        if remaining is None or remaining > 0:
            return remaining
        await self._cancel_now(run)
        return None

    async def _cancel_now(self, run: RunRecord) -> None:
        if run.cancellation_reason is None:
            raise ValueError("Cancellation escalation requires its actual reason")
        command_id = derive_downstream_command_id(self._anchor(run), CANCEL_RUN)
        await self._continue(
            run,
            Command(
                command_id=command_id,
                name=CANCEL_RUN,
                data=CancelRun(
                    context_id=self.context_id,
                    run_id=run.invocation.run_id,
                    reason=run.cancellation_reason,
                    mode=CancellationMode.HARD,
                    mode_origin=CancellationModeOrigin.ESCALATED,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=_SOURCE,
                ),
            ),
        )

    async def _reconcile_code_effects(
        self, state: ContextState, claim: CodeRunClaim, *, process_lives: bool
    ) -> None:
        """Settle what this CodeRun left unsettled and nothing still runs.

        A Handle whose work goes on records its own end, however its code
        ended: the Host's own work always, and work the Agent's process runs
        while that process `process_lives`. A call that waits for an approval
        stays open for its answer.
        """

        for operation in state.current_operations.operations:
            origin = operation.origin
            if (
                isinstance(origin, CodeRunOperationOrigin)
                and origin.claim_message_id == claim.claim_id
                and not (
                    self._code_work is not None
                    and self._code_work.owns(self.context_id, operation.operation_id)
                )
                and not (
                    process_lives
                    and isinstance(operation, NativeOperationRecord)
                    and operation.host_handle_source_operation_id is not None
                )
            ):
                decision = self._operation_recovery(
                    operation, occurred_at=self._clock()
                )
                if decision.command is not None:
                    await self._submit_retry(decision.command)

    async def _settle_lost_code_calls(self, state: ContextState) -> None:
        """End the calls of ended code that the last Host lost while they ran."""

        for operation in state.current_operations.operations:
            if operation.phase is OperationPhase.EXECUTING and outlived_its_code(
                state, operation
            ):
                decision = self._operation_recovery(
                    operation, occurred_at=self._clock()
                )
                if decision.command is not None:
                    await self._submit_retry(decision.command)

    async def _continue_calls(self, continue_calls: ContinueCodeCalls) -> None:
        """Go on with the approved calls whose code has ended, as answers arrive."""

        subscription = self._contexts.subscribe(self.context_id)
        try:
            while not self._stopping:
                state = await self._contexts.current(self.context_id)
                if state.record.lifecycle is not ContextLifecycle.OPEN:
                    return
                if left := calls_left_by_code(state):
                    try:
                        if await self._end_calls_without_flags(state, left):
                            continue
                        await continue_calls(self.context_id)
                    except Exception:
                        # The call is durable: the next change tries it again.
                        logger.exception(
                            "Calls of ended code could not continue; context_id={}",
                            self.context_id,
                        )
                await subscription.receive()
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()

    async def _end_calls_without_flags(
        self, state: ContextState, left: tuple[OperationRecord, ...]
    ) -> bool:
        """Read the flags each call goes on under, and end those without any.

        Returns whether a call ended. No later answer could let it go on.
        """

        ended = False
        for operation in left:
            try:
                await self._with_known_flags_of(
                    state, calling_request(state, operation)
                )
            except StoredRunConfigurationInvalid:
                logger.exception(
                    "A call of ended code lost its flags; operation_id={}",
                    operation.operation_id,
                )
                await self._submit_retry(
                    cancel_unstarted_call(
                        operation, cause=_FLAGS_LOST, occurred_at=self._clock()
                    )
                )
                ended = True
        return ended

    async def _release_code_work(self) -> None:
        """Stop the Handles code left running, and settle what they leave open."""

        if self._code_work is None:
            return
        await self._code_work.release_context(self.context_id)
        try:
            state = await self._contexts.current(self.context_id)
            context_open = state.record.lifecycle is ContextLifecycle.OPEN
            for operation in state.current_operations.operations:
                if (
                    isinstance(operation, NativeOperationRecord)
                    and isinstance(operation.origin, CodeRunOperationOrigin)
                    and operation.host_handle_source_operation_id is not None
                    # A setup outlives this Host while its Context stays open;
                    # the next start of the Context ends it.
                    and not (context_open and is_code_setup_call(operation))
                ):
                    decision = self._operation_recovery(
                        operation, occurred_at=self._clock()
                    )
                    if decision.command is not None:
                        await self._submit_retry(decision.command)
        except (ContextCommandRefused, ContextRuntimeUnavailableError):
            # The next start of this Context settles what it could not record.
            logger.warning(
                "Released Handles stay unsettled; context_id={}", self.context_id
            )

    async def _settle_code_run(
        self,
        settlement: CodeRunSettlement,
        *,
        namespace: AgentDataPlaneNamespaceObservation | None = None,
    ) -> None:
        if settlement.outcome is CodeRunOutcome.INTERRUPTED:
            state = await self._contexts.current(self.context_id)
            submission = state.code_runs.submission(settlement.claim.code_run_id)
            if (
                submission is not None
                and submission.origin is CodeRunOrigin.SUBSCRIPTION
            ):
                # The model submitted no such code in its work, so only this
                # says what the firing was to do.
                settlement = settlement.model_copy(
                    update={
                        "detail": f"{settlement.detail}. Its code was:\n"
                        f"{submission.canonical_code}"
                    }
                )
        command_id = code_run_settlement_command_id(settlement.claim.claim_id)
        message_id = derive_message_id(command_id, 0)
        await self._submit_retry(
            Command(
                command_id=command_id,
                name=SETTLE_CODE_RUN,
                data=SettleCodeRun(
                    message_id=message_id,
                    occurred_at=self._clock(),
                    source=_SOURCE,
                    settlement=settlement,
                    progress_limit=self._execution.max_code_runs_without_progress,
                    namespace=None
                    if namespace is None
                    else namespace.model_dump(mode="json"),
                ),
            ),
            required_message_id=message_id,
        )

    async def _claim_code_run(
        self, submission: CodeRunSubmission, limit: CodeRunLimit | None
    ) -> CodeRunClaim:
        command_id = derive_downstream_command_id(
            MessageId(str(submission.code_run_id)), CLAIM_CODE_RUN
        )
        claim = CodeRunClaim(
            code_run_id=submission.code_run_id,
            context_id=self.context_id,
            claim_id=derive_message_id(command_id, 0),
            goal_revision=submission.goal_revision,
            limit=limit,
        )
        await self._submit_retry(
            Command(
                command_id=command_id,
                name=CLAIM_CODE_RUN,
                data=ClaimCodeRun(
                    message_id=claim.claim_id,
                    occurred_at=self._clock(),
                    source=_SOURCE,
                    claim=claim,
                ),
            ),
            required_message_id=claim.claim_id,
        )
        return claim

    async def _current_instance_flags(self, state: ContextState) -> RequestFlags | None:
        """The Instance's flags, None while the Context may not be read."""

        try:
            return instance_flags(await self._configurations.runtime_file_policy(state))
        except (ContextCommandRefused, ContextRuntimeUnavailableError, PermissionError):
            return None

    async def _cancel_obsolete_code_claim(self, claim: CodeRunClaim) -> bool:
        current = await self._contexts.current(self.context_id)
        if (
            current.record.lifecycle is ContextLifecycle.OPEN
            and claim.goal_revision == current.code_runs.goal_revision.value
            and not self._stopping
        ):
            return False
        await self._settle_code_run(
            CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.CANCELLED,
                detail="The Context stopped or its goal changed before code execution",
            )
        )
        return True

    async def _name_cancelled_commands(self, state: ContextState) -> None:
        """Tell the Agent once which subscriptions a storage upgrade cancelled."""

        cancelled = cancelled_commands_program(state.events)
        if cancelled is None:
            return
        subscription_ids, program = cancelled
        command_id = CommandId(
            derive_intent_digest(
                "event.cancelled-commands",
                str(self.context_id),
                *map(str, subscription_ids),
            )
        )
        code_run_id, _ = code_run_id_forms(command_id)
        if (
            state.code_runs.submission(code_run_id) is not None
            or state.code_runs.settlement(code_run_id) is not None
        ):
            return
        message_id = derive_message_id(CommandId(str(code_run_id)), 0)
        await self._submit_retry(
            Command(
                command_id=command_id,
                name=SUBMIT_CODE_RUN,
                data=SubmitCodeRun(
                    message_id=message_id,
                    occurred_at=self._clock(),
                    source=_SOURCE,
                    submission=CodeRunSubmission(
                        code_run_id=code_run_id,
                        context_id=self.context_id,
                        canonical_code=program,
                        inputs=CodeRuntimePreparation(
                            args=PythonValueGraph(payload=dump_namespace({}))
                        ),
                        goal_revision=state.code_runs.goal_revision.value,
                        title="Name the event subscriptions an update cancelled",
                    ),
                ),
            ),
            required_message_id=message_id,
        )

    async def enqueue_event_code(self, state: ContextState) -> bool:
        if state.record.paused:
            return False
        await self._name_cancelled_commands(state)
        firings = dispatchable_firings(state)[:64]
        for fire in firings:
            subscription = state.events.require(fire.subscription_id).subscription
            command_id = event_code_command_id(fire.message_id)
            code_run_id, _ = fire.code_run_ids
            program = action_program(fire.action)
            parsed = parse_agent_code(program)
            arguments = {"event": event_task_argument(fire.source)}
            now = self._clock()
            message_id = derive_message_id(CommandId(str(code_run_id)), 0)
            await self._submit_retry(
                Command(
                    command_id=command_id,
                    name=SUBMIT_CODE_RUN,
                    data=SubmitCodeRun(
                        message_id=message_id,
                        occurred_at=now,
                        source=_SOURCE,
                        submission=CodeRunSubmission(
                            code_run_id=code_run_id,
                            context_id=self.context_id,
                            canonical_code=parsed.canonical_code
                            if parsed.error is None
                            else program,
                            inputs=CodeRuntimePreparation(
                                args=PythonValueGraph(payload=dump_namespace(arguments))
                            ),
                            goal_revision=state.code_runs.goal_revision.value,
                            notify=subscription.notify,
                            title=subscription.name,
                            subscription_id=subscription.subscription_id,
                            claimed_message_id=fire.claimed_message_id,
                        ),
                    ),
                ),
                required_message_id=message_id,
            )
        return bool(firings)

    async def _run_code_queue(self, factory: CodeRunRuntimeFactory) -> None:
        """Claim every submitted CodeRun and run it beside the others.

        One resident process runs all of this Context's CodeRuns. It opens
        with the first CodeRun, closes when the Context's execution authority
        changes or a CodeRun leaves it unusable, and is reclaimed after it has
        run nothing for the configured idle period, and the sessions its code
        opened close with it then. Code never waits for code of
        a request with other flags. Beside narrower code it runs under the
        narrower flags. Beside wider code the Host and the process's file
        functions hold it to its own, while the process's OS sandbox stays the
        wider one. A process of its own follows once nothing runs.
        """

        subscription = self._contexts.subscribe(self.context_id)
        execute: ExecuteCodeRun | None = None
        resident_policy: CurrentFilePolicy | None = None
        resident_security = RequestFlags()
        idle_seconds = self._residency.code_idle_reclaim_seconds
        try:
            async with AsyncExitStack() as residency, anyio.create_task_group() as runs:
                try:
                    while not self._stopping:
                        state = await self._contexts.current(self.context_id)
                        if state.record.lifecycle is not ContextLifecycle.OPEN:
                            if state.record.lifecycle is ContextLifecycle.CLOSING:
                                await self._cancel_closing_code(state)
                            return
                        if (
                            execute is not None
                            and self._code_residency_broken
                            and not self._code_running
                        ):
                            await residency.aclose()
                            execute = None
                        if execute is None:
                            self._code_residency_broken = False
                        unclaimed = state.code_runs.unclaimed()
                        if not unclaimed:
                            try:
                                dispatched = await self.enqueue_event_code(state)
                            except ContextCommandRefused as error:
                                current = await self._contexts.current(self.context_id)
                                if (
                                    current.record.lifecycle
                                    is not ContextLifecycle.OPEN
                                ):
                                    continue
                                if (
                                    current.code_runs.goal_revision
                                    != state.code_runs.goal_revision
                                    or (
                                        isinstance(error, EventFiringDispatchRefused)
                                        and current.log_position != state.log_position
                                    )
                                ):
                                    continue
                                raise
                            if dispatched:
                                continue
                            if execute is not None and not self._code_running:
                                reclaim = self._code_capacity.idle(self.context_id)
                                try:
                                    with anyio.move_on_after(idle_seconds) as idle:
                                        await _receive_unless(subscription, reclaim)
                                finally:
                                    self._code_capacity.busy(self.context_id)
                                if (
                                    idle.cancelled_caught or reclaim.is_set()
                                ) and not self._code_running:
                                    if idle.cancelled_caught:
                                        await execute.close_sessions()
                                    await residency.aclose()
                                    execute = None
                                continue
                            await subscription.receive()
                            continue
                        submission = unclaimed[0]
                        # Code may outlive the Run whose flags it runs under.
                        security: RequestFlags | None
                        try:
                            state = await self._with_known_flags_of(
                                state, submitting_request(state, submission)
                            )
                        except StoredRunConfigurationInvalid:
                            logger.exception(
                                "Code lost its flags; code_run_id={}",
                                submission.code_run_id,
                            )
                            security = None
                        else:
                            security = code_run_security(state, submission)
                        limit: CodeRunLimit | None = None
                        if security is not None and self._code_running:
                            self._code_ended = anyio.Event()
                            instance = await self._current_instance_flags(state)
                            if instance is not None:
                                limit = limit_beside_running_code(
                                    state, security, instance=instance
                                )
                            if limit is not None:
                                security = limit.flags
                            elif instance is None or narrower_sandbox(
                                resident_security, security, instance=instance
                            ):
                                # The process is about to end: its last code
                                # settled, or the Context lost its authority.
                                await _receive_unless(subscription, self._code_ended)
                                continue
                        control_revision = state.record.control_revision
                        try:
                            async with self._code_value_lock:
                                claim = await self._claim_code_run(submission, limit)
                        except ContextCommandRefused:
                            current = await self._contexts.current(self.context_id)
                            if current.record.lifecycle is not ContextLifecycle.OPEN:
                                continue
                            raise
                        if await self._cancel_obsolete_code_claim(claim):
                            continue
                        if security is None:
                            await self._settle_code_run(
                                CodeRunSettlement(
                                    claim=claim,
                                    outcome=CodeRunOutcome.INTERRUPTED,
                                    detail=f"This code did not start. {_FLAGS_LOST}",
                                )
                            )
                            continue
                        try:
                            state = await self._contexts.current(self.context_id)
                            current = await self._configurations.runtime_file_policy(
                                state
                            )
                            file_policy = with_run_security(current, security)
                            process_policy = with_run_security(
                                current, resident_security
                            )
                            if execute is not None and (
                                resident_policy is None
                                or not process_policy.keeps_authority_of(
                                    resident_policy
                                )
                                or (
                                    not self._code_running
                                    and (
                                        file_policy.lineage.sandbox
                                        is not process_policy.lineage.sandbox
                                        or not await execute.is_current(state)
                                    )
                                )
                            ):
                                for active in tuple(self._code_running.values()):
                                    active.cancel(
                                        "The Context execution authority changed "
                                        "during this CodeRun"
                                    )
                                while self._code_running:
                                    await subscription.receive()
                                await residency.aclose()
                                execute = None
                            if execute is None:
                                resident_security = security
                                process_policy = file_policy
                            resident_policy = process_policy
                            if await self._cancel_obsolete_code_claim(claim):
                                continue
                            if execute is None:
                                await residency.enter_async_context(
                                    self._code_capacity.hold(self.context_id)
                                )
                                execute = await residency.enter_async_context(
                                    factory(submission, file_policy=file_policy)
                                )
                                self._code_residency_broken = False
                            if await self._cancel_obsolete_code_claim(claim):
                                continue
                        except Exception:
                            logger.exception(
                                "Code residency could not open for claim: {}",
                                claim.claim_id,
                            )
                            await residency.aclose()
                            execute = None
                            if await self._cancel_obsolete_code_claim(claim):
                                continue
                            await self._settle_code_run(
                                CodeRunSettlement(
                                    claim=claim,
                                    outcome=CodeRunOutcome.INTERRUPTED,
                                    detail="The CodeRun process could not start",
                                )
                            )
                            continue
                        active = _RunningCode(
                            claim=claim,
                            control_revision=control_revision,
                            policy=file_policy,
                            security=security,
                            execute=execute,
                        )
                        self._code_running[claim.claim_id] = active
                        runs.start_soon(self._run_code, active, submission)
                finally:
                    if self._code_running:
                        runs.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self._release_code_work()
                finally:
                    await subscription.aclose()

    async def _cancel_closing_code(self, state: ContextState) -> None:
        """Settle submitted code without starting any more execution."""

        for active in tuple(self._code_running.values()):
            active.cancel(_CODE_CONTEXT_CLOSING)
        for submission in state.code_runs.unclaimed():
            reason = submission.cancel_reason or _CODE_CONTEXT_CLOSING
            if submission.cancel_reason is None:
                command_id = derive_downstream_command_id(
                    MessageId(str(submission.code_run_id)), CANCEL_CODE_RUN
                )
                message_id = derive_message_id(command_id, 0)
                await self._submit_retry(
                    Command(
                        command_id=command_id,
                        name=CANCEL_CODE_RUN,
                        data=CancelCodeRun(
                            message_id=message_id,
                            occurred_at=self._clock(),
                            source=_SOURCE,
                            cancellation=CodeRunCancelRequested(
                                context_id=self.context_id,
                                code_run_id=submission.code_run_id,
                                reason=reason,
                            ),
                        ),
                    ),
                    required_message_id=message_id,
                )
            # A closing Context can claim cancelled submissions only to settle
            # them; no runtime is opened and no code is sent to the sandbox.
            claim = await self._claim_code_run(submission, None)
            await self._settle_code_run(
                CodeRunSettlement(
                    claim=claim,
                    outcome=CodeRunOutcome.CANCELLED,
                    detail=reason,
                )
            )
        while self._code_running:
            self._code_ended = anyio.Event()
            await self._code_ended.wait()

    async def _run_code(
        self, active: _RunningCode, submission: CodeRunSubmission
    ) -> None:
        """Run one CodeRun to its single settlement."""

        claim = active.claim
        settled = False
        stopped_detail = "The CodeRun process stopped"

        async def settle(
            settlement: CodeRunSettlement,
            *,
            namespace: AgentDataPlaneNamespaceObservation | None = None,
        ) -> None:
            nonlocal settled
            if settlement.claim != claim:
                raise ValueError("Code executor returned another claim")
            if (
                settlement.outcome is CodeRunOutcome.CANCELLED
                and active.cancellation_detail is not None
            ):
                settlement = settlement.model_copy(
                    update={"detail": active.cancellation_detail}
                )
            if self._execute_inference is None:
                # Steps own the Agent's namespace on this Host, and one may be
                # running: this CodeRun's names end with it, and the next
                # process starts from the namespace the Steps left.
                settlement = settlement.model_copy(update={"namespace_commit": None})
                self._code_residency_broken = True
            if settlement.outcome is CodeRunOutcome.INTERRUPTED:
                # The process that ran this code stopped: the next CodeRun
                # starts a new one from the committed namespace.
                self._code_residency_broken = True
            with anyio.CancelScope(shield=True):
                if settlement.outcome in {
                    CodeRunOutcome.FAILED,
                    CodeRunOutcome.INTERRUPTED,
                    CodeRunOutcome.CANCELLED,
                }:
                    await self._reconcile_code_effects(
                        await self._contexts.current(self.context_id),
                        claim,
                        # Code that failed or was cancelled leaves its process
                        # running, and with it the Handles it started.
                        process_lives=settlement.outcome
                        is not CodeRunOutcome.INTERRUPTED,
                    )
                await self._settle_code_run(settlement, namespace=namespace)
            settled = True

        try:
            async with anyio.create_task_group() as watchers:
                watchers.start_soon(self._enforce_code_cancellation, active)
                watchers.start_soon(self._remind_code_progress, active, submission)
                with active.scope:
                    await self._observe_code_cancellation()
                    try:
                        await active.execute(submission, claim, settle)
                    except SandboxCrashError as crash:
                        # Publication can lose the sandbox after its code ran.
                        # Preserve the known cause before the task group wraps
                        # it, while still using the existing broken-residency
                        # settlement and reconciliation path.
                        stopped_detail = (
                            code_run_peer_loss_detail(crash) or stopped_detail
                        )
                        raise
                watchers.cancel_scope.cancel()
        except Exception:
            logger.exception("Code executor lost its claim: {}", claim.claim_id)
        finally:
            self._code_running.pop(claim.claim_id, None)
            self._code_ended.set()
            if not settled:
                # The process may still be running this CodeRun's code, so it
                # is closed once nothing else runs there.
                self._code_residency_broken = True
                with anyio.CancelScope(shield=True):
                    try:
                        stopped_at = active.execute.stop_points().get(
                            str(claim.claim_id)
                        )
                    except Exception:
                        stopped_at = None
                    cancelled = active.cancellation_detail is not None
                    try:
                        await settle(
                            CodeRunSettlement(
                                claim=claim,
                                outcome=(
                                    CodeRunOutcome.CANCELLED
                                    if cancelled
                                    else CodeRunOutcome.INTERRUPTED
                                ),
                                detail=active.cancellation_detail or stopped_detail,
                                stopped_at=stopped_at,
                            )
                        )
                    except ContextCommandRefused:
                        logger.warning(
                            "Code settlement refused for claim: {}", claim.claim_id
                        )
            self._wake()

    async def _remind_code_progress(
        self, active: _RunningCode, submission: CodeRunSubmission
    ) -> None:
        """Remind the model a CodeRun still runs, each time after twice the wait."""

        wait = submission.progress_reminder_seconds
        if wait is None:
            return
        claim = active.claim
        started = anyio.current_time()
        ordinal = 0
        while True:
            await anyio.sleep(wait)
            wait *= 2
            ordinal += 1
            try:
                stopped_at = active.execute.stop_points().get(str(claim.claim_id))
            except Exception:
                stopped_at = None
            command_id = CommandId(
                derive_intent_digest(
                    str(REMIND_CODE_RUN), str(claim.claim_id), str(ordinal)
                )
            )
            message_id = derive_message_id(command_id, 0)
            try:
                await self._submit_retry(
                    Command(
                        command_id=command_id,
                        name=REMIND_CODE_RUN,
                        data=RemindCodeRun(
                            message_id=message_id,
                            occurred_at=self._clock(),
                            source=_SOURCE,
                            reminder=CodeRunStillRunning(
                                code_run_id=submission.code_run_id,
                                context_id=self.context_id,
                                claim_id=claim.claim_id,
                                ordinal=ordinal,
                                elapsed_seconds=anyio.current_time() - started,
                                title=submission.title,
                                stopped_at=stopped_at,
                            ),
                        ),
                    ),
                    required_message_id=message_id,
                )
            except ContextCommandRefused:
                return

    async def _enforce_code_cancellation(self, active: _RunningCode) -> None:
        """Cancel a CodeRun in its process, then abandon it if it does not end."""

        await active.cancel_requested.wait()
        try:
            await active.execute.cancel(active.claim)
        except Exception:
            logger.exception("Code cancellation failed: {}", active.claim.claim_id)
        await anyio.sleep(_CODE_CANCEL_GRACE_SECONDS)
        active.scope.cancel()

    async def _observe_code_cancellation(self) -> None:
        # One observation at a time: each compares the policy it reads with
        # the one before it, so a policy read earlier must not be judged later.
        async with self._code_observation_lock:
            await self._observe_code_cancellation_held()

    async def _observe_code_cancellation_held(self) -> None:
        running = tuple(self._code_running.values())
        if not running:
            return
        try:
            state = await self._contexts.current(self.context_id)
        except ContextRuntimeUnavailableError:
            for active in running:
                active.cancel("The Context execution authority became unavailable")
            return
        if state.record.lifecycle is not ContextLifecycle.OPEN:
            for active in running:
                active.cancel(_CODE_CONTEXT_CLOSING)
            return
        policy: CurrentFilePolicy | None
        try:
            state, policy = await self._configurations.runtime_file_authority(
                self.context_id
            )
        except (ContextCommandRefused, ContextRuntimeUnavailableError, PermissionError):
            policy = None
        try:
            # A goal revision changes the authority too; the revision may land
            # while the policy is read, and then it is the reason.
            goal_revision = (
                await self._contexts.current(self.context_id)
            ).code_runs.goal_revision.value
        except ContextRuntimeUnavailableError:
            goal_revision = state.code_runs.goal_revision.value
        for active in running:
            claim = active.claim
            submission = state.code_runs.running_submission(claim.claim_id)
            held = (
                None if policy is None else with_run_security(policy, active.security)
            )
            if claim.goal_revision != goal_revision:
                active.cancel(CODE_RUN_GOAL_CHANGED)
            elif held is None or not held.keeps_authority_of(active.policy):
                active.cancel(
                    "The Context execution authority changed during this CodeRun"
                )
            elif submission is not None and submission.cancel_reason is not None:
                active.cancel(submission.cancel_reason)
            elif state.record.last_cancel_revision > active.control_revision:
                active.cancel("The operator cancelled this CodeRun")
            else:
                # What was widened here counts as held from now on, so taking
                # it back is a narrowing.
                active.policy = held

    async def _watch(self, subscription: ContextLogAdvanceSubscription) -> None:
        while True:
            await subscription.receive()
            await self._observe_code_cancellation()
            self._wake()

    async def run(
        self, *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED
    ) -> None:
        subscription = self._contexts.subscribe(self.context_id)
        try:
            # Subscribe first, then recover exactly the current materialized state.
            state = await self._supervised_state()
            # A settled Context keeps no interrupted Step and no working Run.
            ends_steps = self._execute_inference is not None and not isinstance(
                state, CurrentContextState
            )
            if ends_steps:
                await self._request_controlled(state)
                for run in state.runs:
                    if run.phase not in MUTATING_RUN_PHASES:
                        continue
                    for command in cancel_unstarted_operations(
                        state, run.invocation.run_id, occurred_at=self._clock()
                    ):
                        await self._submit_retry(command)
                state = await self._supervised_state()
            self._unsettled_runs.update(
                run.invocation.run_id
                for run in state.runs
                if run.phase not in SETTLED_RUN_PHASES
            )
            try:
                # Current state holds no active Step and no running Run, so
                # there is nothing interrupted to plan for.
                recovery_commands = (
                    ()
                    if isinstance(state, CurrentContextState)
                    else plan_interrupted_step_recovery(
                        state,
                        recovered_by=RuntimeComponentId("context-execution"),
                        occurred_at=self._clock(),
                        operation_recovery=self._operation_recovery,
                        steps_ended=ends_steps,
                    )
                )
            except Exception:
                logger.exception(
                    "Interrupted-step recovery planning failed; failing remaining "
                    "RUNNING executions"
                )
                recovered = await self._snapshot()
                for run in recovered.runs:
                    if run.phase is RunPhase.RUNNING:
                        await self._fail_run(run)
            else:
                for command in recovery_commands:
                    await self._submit_retry(command)
                # A Run left RUNNING with no active Step, whether recovery
                # just settled its interrupted Step or the stop came between
                # two Steps, lost nothing: reconciliation admits its next Step
                # on a Host that runs Steps.
                if ends_steps:
                    await self._end_step_runs()
            if state.code_runs.running:
                positions = read_code_run_positions(
                    context_runtime_artifacts_root(self._instance_root, self.context_id)
                )
                for claim in state.code_runs.running:
                    await self._reconcile_code_effects(
                        state, claim, process_lives=False
                    )
                    await self._settle_code_run(
                        CodeRunSettlement(
                            claim=claim,
                            outcome=CodeRunOutcome.INTERRUPTED,
                            detail="The Host stopped while this CodeRun ran",
                            stopped_at=positions.get(str(claim.claim_id)),
                        )
                    )
            await self._settle_lost_code_calls(state)
            await self._end_interrupted_maintenance()
            async with anyio.create_task_group() as group:
                self._group = group
                group.start_soon(self._watch, subscription)
                if self._code_runtime_factory is not None:
                    group.start_soon(self._run_code_queue, self._code_runtime_factory)
                if self._continue_code_calls is not None:
                    group.start_soon(self._continue_calls, self._continue_code_calls)
                task_status.started()
                while True:
                    remaining = None
                    with anyio.CancelScope() as reconcile:
                        self._reconcile_scope = reconcile
                        if self._abandon_reconcile:
                            reconcile.cancel()
                        state = await self._supervised_state()
                        remaining = await self._reconcile(state)
                    self._reconcile_scope = None
                    if self._stopping and self._dispatching is None:
                        break
                    if remaining is None:
                        await self._wake_receive.receive()
                    else:
                        with anyio.move_on_after(remaining):
                            await self._wake_receive.receive()
                        latest = await self._supervised_state()
                        for run in latest.runs:
                            if run.phase is RunPhase.CANCELLING:
                                await self._escalate_if_due(run)
                await self._close_resident()
                group.cancel_scope.cancel()
        finally:
            self._group = None
            try:
                with anyio.CancelScope(shield=True):
                    try:
                        await self._close_resident(hard=True)
                    finally:
                        await self._release_all_residencies()
                        await subscription.aclose()
                        self._unsubscribe_capacity()
                        await self._wake_send.aclose()
                        await self._wake_receive.aclose()
            except BaseException as error:
                self.resource_release.outcome = Failure(error)
                raise
            else:
                self.resource_release.outcome = Success(None)
            finally:
                self._done.set()

    async def stop(self, *, abandon_reconcile: bool = False) -> None:
        """Stop the loop; ``abandon_reconcile`` is for a caller holding admission.

        Reconciliation is idempotent from committed state, so work abandoned here
        is redone by the next start of this Context.
        """
        if abandon_reconcile:
            self._abandon_reconcile = True
            if self._reconcile_scope is not None:
                self._reconcile_scope.cancel()
            if self._group is not None:
                self._group.cancel_scope.cancel()
        if not self._stopping:
            self._stopping = True
            if self._admission_scope is not None:
                self._admission_scope.cancel()
            if self._group is not None and not abandon_reconcile:
                self._group.cancel_scope.deadline = (
                    anyio.current_time()
                    + self._execution.cancellation_escalation_seconds
                )
        if not self._done.is_set():
            self._wake()
        await self._done.wait()


class _StartRecorder(TaskStatus[None]):
    """Forward a loop's start, remembering whether it happened.

    Only the first loop of a Context reports to the caller of `start`; a
    replacement started after a crash reports to nobody.
    """

    def __init__(self, status: TaskStatus[None]) -> None:
        self._status = status
        self.fired = False

    def started(self, value: None = None) -> None:
        if self.fired:
            return
        self.fired = True
        self._status.started(value)


class ContextExecutionSupervisor:
    """One structured Run loop per resident Context, with independent failure scope."""

    def __init__(
        self,
        *,
        contexts: ExecutionContexts,
        configurations: ExecutionConfigurations,
        runtime_factory: RunRuntimeFactory,
        filesystem: RunFilesystemResolver,
        projection_factory: RunProjectionFactory,
        continuation_planner_factory: RunContinuationPlannerFactory,
        retained_front: RetainedFrontForStep,
        opening_facts: RunOpeningFactsResolver,
        complete_run: RunCompletion,
        step_admission: AdmitRunStep,
        instance_root: Path,
        clock: Callable[[], OccurredAt],
        execution_config: ExecutionConfig,
        residency_config: ResidencyConfig,
        diagnostics: RuntimeDiagnosticSink | None = None,
        restart_policy: ObserverRestartPolicy = OBSERVER_RESTART_POLICY,
        operation_recovery: InterruptedOperationRecovery = settle_interrupted_operation,
        code_runtime_factory: CodeRunRuntimeFactory | None = None,
        code_work: CodeRunHandleWork | None = None,
        continue_code_calls: ContinueCodeCalls | None = None,
        execute_inference: ExecuteContextInference | None = None,
        transcript_presentation: TranscriptPresentation = (
            TranscriptPresentation.STATE_PROJECTING
        ),
    ) -> None:
        self._contexts = contexts
        self._diagnostics = diagnostics
        self._restart_policy = restart_policy
        self._configurations = configurations
        self._runtime_factory = runtime_factory
        self._filesystem_resolver = filesystem
        self._projection_factory = projection_factory
        self._planner_factory = continuation_planner_factory
        self._retained_front = retained_front
        self._opening_facts = opening_facts
        self._complete_run = complete_run
        self._step_admission = step_admission
        self._instance_root = instance_root
        self._clock = clock
        self._execution = execution_config
        self._operation_recovery = operation_recovery
        self._code_runtime_factory = code_runtime_factory
        self._code_work = code_work
        self._continue_code_calls = continue_code_calls
        self._execute_inference = execute_inference
        self._transcript_presentation = transcript_presentation
        self._residency = residency_config
        self._residency_capacity = RunResidencyCapacity(
            residency_config.max_resident_tasks
        )
        self._code_capacity = CodeResidencyPool(residency_config.max_resident_tasks)
        self._loops: dict[ContextId, ContextRunLoop] = {}
        self._faults: dict[ContextId, Exception] = {}
        self._resource_releases: dict[ContextId, _ExecutionResourceRelease] = {}
        self._locks: dict[ContextId, anyio.Lock] = {}
        self._group: TaskGroup | None = None
        self._lifetime: (
            AbstractAsyncContextManager[ContextExecutionSupervisor] | None
        ) = None

    async def __aenter__(self) -> ContextExecutionSupervisor:
        if self._lifetime is not None:
            raise RuntimeError("Context execution supervisor lifetime is already open")
        lifetime = self.running()
        self._lifetime = lifetime
        return await lifetime.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        lifetime = self._lifetime
        if lifetime is None:
            raise RuntimeError("Context execution supervisor lifetime is not open")
        try:
            return await lifetime.__aexit__(exc_type, exc, traceback)
        finally:
            self._lifetime = None

    async def start(self, context_id: ContextId) -> None:
        group = self._group
        if group is None:
            raise RuntimeError("Context execution supervisor lifetime is not open")
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            fault = self._faults.get(context_id)
            if fault is not None:
                raise RuntimeError(
                    f"Context execution is unavailable: {context_id}"
                ) from fault
            existing = self._loops.get(context_id)
            if existing is not None and not existing._stopping:
                return
            if existing is not None:
                await existing.stop()
                fault = self._faults.get(context_id)
                if fault is not None:
                    raise RuntimeError(
                        f"Context execution is unavailable: {context_id}"
                    ) from fault
                if self._loops.get(context_id) is existing:
                    self._loops.pop(context_id)
            loop = self._new_loop(context_id)
            try:
                await group.start(self._serve, loop)
            except BaseException:
                self._loops.pop(context_id, None)
                raise

    def _new_loop(self, context_id: ContextId) -> ContextRunLoop:
        loop = ContextRunLoop(
            context_id=context_id,
            contexts=self._contexts,
            configurations=self._configurations,
            runtime_factory=self._runtime_factory,
            filesystem=self._filesystem_resolver,
            projection_factory=self._projection_factory,
            continuation_planner=self._planner_factory(context_id=context_id),
            retained_front=self._retained_front,
            opening_facts=self._opening_facts,
            complete_run=self._complete_run,
            step_admission=self._step_admission,
            instance_root=self._instance_root,
            clock=self._clock,
            execution_config=self._execution,
            residency_config=self._residency,
            residency_capacity=self._residency_capacity,
            code_capacity=self._code_capacity,
            code_runtime_factory=self._code_runtime_factory,
            code_work=self._code_work,
            continue_code_calls=self._continue_code_calls,
            execute_inference=self._execute_inference,
            operation_recovery=self._operation_recovery,
            transcript_presentation=self._transcript_presentation,
        )
        self._resource_releases[context_id] = loop.resource_release
        self._loops[context_id] = loop
        return loop

    async def _serve(
        self, loop: ContextRunLoop, *, task_status: TaskStatus[None]
    ) -> None:
        """Run one Context's loop, replacing a crashed one up to the restart bound.

        A loop that fails after it started records a diagnostic for its Context
        and is replaced after the restart policy's doubling delay;
        reconciliation is idempotent from committed state, so the new loop
        recovers what the old one left. A failure before the first start, a
        stop requested meanwhile, a replacement that cannot be built, or
        failures past the bound leave the
        Context's execution isolated as unavailable, which the last diagnostic
        states. Other Contexts are never affected.
        """

        policy = self._restart_policy
        context_id = loop.context_id
        started = _StartRecorder(task_status)
        failures = 0
        try:
            while True:
                began_at = anyio.current_time()
                try:
                    await loop.run(task_status=started)
                    break
                except Exception as error:
                    if anyio.current_time() - began_at >= policy.stable_seconds:
                        failures = 0
                    failures += 1
                    restart = (
                        started.fired
                        and not loop._stopping
                        and failures <= policy.attempts
                    )
                    delay = policy.first_delay_seconds * 2 ** (failures - 1)
                    logger.exception(
                        "Context execution stopped: context_id={}", context_id
                    )
                    self._publish_execution_failure(
                        context_id, error, delay=delay if restart else None
                    )
                    if not restart:
                        self._faults[context_id] = error
                        break
                await anyio.sleep(delay)
                if loop._stopping or self._loops.get(context_id) is not loop:
                    break
                try:
                    replacement = self._new_loop(context_id)
                except Exception as error:
                    # The Context cannot be opened again, as when its owner
                    # failed: its execution stays unavailable with that cause.
                    logger.exception(
                        "Context execution could not restart: context_id={}",
                        context_id,
                    )
                    self._publish_execution_failure(context_id, error, delay=None)
                    self._faults[context_id] = error
                    break
                loop = replacement
        finally:
            if self._loops.get(context_id) is loop:
                self._loops.pop(context_id)
        if context_id not in self._faults:
            # The stop waiter may have left before this owner's cleanup finished.
            # Its actual exit must wake close reconciliation without a new fact.
            with anyio.CancelScope(shield=True):
                try:
                    state = await self._contexts.current(context_id)
                    if state.record.lifecycle is ContextLifecycle.CLOSING:
                        await self._contexts.request_close_reconciliation(context_id)
                except Exception:
                    logger.exception(
                        "Context cleanup completion notification failed: context_id={}",
                        context_id,
                    )

    def _publish_execution_failure(
        self, context_id: ContextId, error: Exception, *, delay: float | None
    ) -> None:
        """State one execution loop failure once, and what happens next."""

        if self._diagnostics is None:
            return
        outcome = (
            "its execution is unavailable until Perdura restarts"
            if delay is None
            else f"restarting in {delay:g}s"
        )
        self._diagnostics.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.CONTEXT_EXECUTION_FAILED,
                occurred_at=time.time(),
                context_id=context_id,
                summary=(
                    f"Context execution loop stopped ({type(error).__name__}); "
                    f"{outcome}"
                ),
            )
        )

    async def stop(self, context_id: ContextId) -> None:
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            loop = self._loops.get(context_id)
            if loop is None:
                return
            await loop.stop()
            fault = self._faults.get(context_id)
            if fault is not None:
                raise RuntimeError(f"Context execution failed: {context_id}") from fault

    async def quiesce(self, context_id: ContextId) -> None:
        """Join execution and require its independently recorded resource release.

        Callers hold the admission coordinator, which reconciliation also takes.
        """
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            loop = self._loops.get(context_id)
            if loop is not None:
                await loop.stop(abandon_reconcile=True)
            release = self._resource_releases.get(context_id)
            if release is None:
                return
            outcome = release.outcome
            if outcome is None:
                raise RuntimeError(
                    f"Context execution resource release is unconfirmed: {context_id}"
                )
            if isinstance(outcome, Failure):
                raise RuntimeError(
                    f"Context execution resource release failed: {context_id}"
                ) from outcome.failure()

    async def _watch_inherited_code_authority(
        self, subscription: ContextChangeSubscription
    ) -> None:
        try:
            while True:
                changes = await subscription.receive()
                for loop in tuple(self._loops.values()):
                    running = tuple(loop._code_running.values())
                    if not running:
                        continue
                    if (
                        changes.unscoped
                        or not changes.contexts
                        or any(
                            node.context_id in changes.contexts
                            for active in running
                            for node in active.policy.lineage.nodes[:-1]
                        )
                    ):
                        await loop._observe_code_cancellation()
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ContextExecutionSupervisor]:
        if self._group is not None:
            raise RuntimeError("Context execution supervisor lifetime is already open")
        async with anyio.create_task_group() as group:
            self._group = group
            try:
                if self._code_runtime_factory is not None:
                    group.start_soon(
                        self._watch_inherited_code_authority,
                        self._contexts.subscribe_changes(),
                    )
                yield self
            finally:
                failures: list[Exception] = []
                with anyio.CancelScope(shield=True):
                    for context_id in tuple(self._loops):
                        try:
                            await self.stop(context_id)
                        except Exception as error:
                            failures.append(error)
                self._group = None
                group.cancel_scope.cancel()
                if failures:
                    raise ExceptionGroup("Context execution shutdown failed", failures)
