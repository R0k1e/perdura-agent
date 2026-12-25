"""One task per open Context runs its inference and its code from committed state.

Each Context has an inference lane, which dispatches the admitted inference,
and a code lane, which claims submitted CodeRuns and runs them beside each
other in one resident process. What retired Runs left open is closed once
when a Context's task starts."""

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
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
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
from perdura.app.code_windows import CodeWindows
from perdura.app.context_actor_access import (
    ContextChangeSubscription,
    ContextLogAdvanceSubscription,
    ContextRuntimeUnavailableError,
)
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
from perdura.infra.runtime.execution.code_run_sandbox import (
    code_run_death_type,
    code_run_peer_loss_detail,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CodeRunLoopBlock,
    read_code_run_positions,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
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
    FIRING_CODE_FOLLOWS,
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
    discardable_value_digests,
    retained_python_value_refs,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.unread_configuration import (
    StoredRunConfigurationInvalid,
)
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueGraph,
)
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
    WorkspaceFolderMissing,
    error_category,
)
from perdura.kernel.legacy.closure import legacy_closure, needs_closure
from perdura.kernel.legacy.runs import open_runs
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
from perdura.kernel.run.failure import InferenceRequestFailed, RunFailure
from perdura.kernel.run.generation_recovery import (
    namespace_lineage,
    retained_generation_references,
)
from perdura.kernel.run.runtime_projection import (
    calling_request,
    code_run_security,
    instance_flags,
    limit_beside_running_code,
    narrower_sandbox,
    submitting_request,
    with_run_security,
)
from perdura.kernel.syscall.interrupted_operation_recovery import (
    InterruptedOperationRecovery,
    cancel_unstarted_call,
    settle_interrupted_operation,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from returns.result import Failure, Result, Success

# Each pass ends at least one retired Run or Step, or the closure is done.
_CLOSURE_PASSES = 16
# The Agent reads this as the cause of what could not go on.
_FLAGS_LOST = (
    "The stored settings of its request cannot be read, so what it may do is unknown"
)
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-execution"),
)


def _start_failure_detail(error: Exception) -> str:
    """What the Agent is told when its code's process could not start.

    A missing workspace folder is the person's to put back, so the sentence
    names it; any other cause stays in the log.
    """

    if isinstance(error, WorkspaceFolderMissing):
        return f"The CodeRun process could not start. {error}."
    return "The CodeRun process could not start"


def _root_cause(error: BaseException) -> str:
    """The innermost cause of an error, one line, for a settlement's detail."""

    cause: BaseException = error
    while True:
        if isinstance(cause, BaseExceptionGroup) and cause.exceptions:
            cause = cause.exceptions[0]
        elif cause.__cause__ is not None:
            cause = cause.__cause__
        else:
            break
    text = " ".join(str(cause).split())
    return f"{type(cause).__name__}: {text}" if text else type(cause).__name__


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

    async def prepare_configuration(self, configuration: ResolvedContext) -> object: ...

    async def with_request_configuration(
        self, state: ContextState, run_id: RunId | None
    ) -> ContextState:
        """The state with what states the flags of a retired Run's request.

        Raises `StoredRunConfigurationInvalid` when that record is lost.
        """
        ...

    async def inference_execution(
        self, state: ContextState, inference_id: OperationId
    ) -> InferenceExecution: ...


# How long a cancelled CodeRun may take to end before its process is closed.
_CODE_CANCEL_GRACE_SECONDS = 10.0
# How often the Host reads whether a CodeRun's synchronous code holds the loop.
_CODE_LOOP_POLL_SECONDS = 1.0
_CODE_LOOP_BLOCKED_INTENT = "code_run.loop_blocked"
_CODE_CONTEXT_CLOSING = "The Context is closing"
_PROCESS_STOPPED = "The CodeRun process stopped"
_HOST_STOPPED = "The Host stopped while this CodeRun ran"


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

    @property
    def accepts_code(self) -> bool:
        """Whether the process still runs code; one that ended never does again."""
        ...

    async def cancel(self, claim: CodeRunClaim) -> bool:
        """Cancel this CodeRun's code; False when it was never sent.

        False comes without suspending: a caller that cancels the CodeRun's
        scope at once keeps the code unsent.
        """
        ...

    def stop_points(self) -> dict[str, CodeRunStopPoint]: ...

    def loop_block(self) -> CodeRunLoopBlock | None:
        """The CodeRun whose synchronous code holds the process's event loop."""
        ...

    async def is_current(self, state: ContextState) -> bool:
        """Whether a process started now would have the same Tools and time zone."""
        ...

    async def close_sessions(self) -> None:
        """Close every shell, browser and MCP session the Context's code opened."""
        ...

    async def reconcile_sessions(self) -> None:
        """Release sessions no committed namespace references when safe."""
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


class AdmissionHold(Protocol):
    """Holds inference admission for a Context while its code is recovered."""

    def hold_admission(self, context_id: ContextId) -> None: ...
    def release_admission(self, context_id: ContextId) -> None: ...
    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None: ...


class RetiredRunCompletion(Protocol):
    """Release the retired Runs this open ended, and tell what they delivered."""

    async def __call__(self, state: ContextState, ended: frozenset[RunId]) -> None: ...


@dataclass
class _ExecutionResourceRelease:
    outcome: Result[None, BaseException] | None = None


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


class ContextLanes:
    """One Context's inference lane and code lane; durable state stays in its Actor."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        contexts: ExecutionContexts,
        configurations: ExecutionConfigurations,
        complete_retired_runs: RetiredRunCompletion | None = None,
        instance_root: Path,
        clock: Callable[[], OccurredAt],
        execution_config: ExecutionConfig,
        residency_config: ResidencyConfig,
        code_capacity: CodeResidencyPool,
        operation_recovery: InterruptedOperationRecovery = settle_interrupted_operation,
        code_runtime_factory: CodeRunRuntimeFactory | None = None,
        code_work: CodeRunHandleWork | None = None,
        continue_code_calls: ContinueCodeCalls | None = None,
        execute_inference: ExecuteContextInference,
        code_windows: CodeWindows,
        admission: AdmissionHold | None = None,
    ) -> None:
        self.context_id = context_id
        self._contexts = contexts
        self._code_windows = code_windows
        self._admission = admission
        self._configurations = configurations
        self._complete_retired_runs = complete_retired_runs
        self._instance_root = instance_root
        self._generations = FilesystemNamespaceGenerationStore(instance_root)
        self._clock = clock
        self._execution = execution_config
        self._residency = residency_config
        self._code_capacity = code_capacity
        self._operation_recovery = operation_recovery
        self._code_runtime_factory = code_runtime_factory
        self._code_work = code_work
        self._continue_code_calls = continue_code_calls
        self._execute_inference = execute_inference
        self._wake_send, self._wake_receive = anyio.create_memory_object_stream[None](1)
        self._code_value_lock = anyio.Lock()
        self._code_observation_lock = anyio.Lock()
        self._code_running: dict[MessageId, _RunningCode] = {}
        self._code_ended = anyio.Event()
        self._code_residency_broken = False
        self._dispatching: MessageId | None = None
        self._inference_dispatch: tuple[OperationId, anyio.CancelScope] | None = None
        self._stopping = False
        # Reconciliation takes the admission hold, so a stop requested by that
        # hold's owner abandons it instead of waiting on itself.
        self._abandon_reconcile = False
        self._reconcile_scope: anyio.CancelScope | None = None
        # Admission is not a Step. Stop cancels only this wait.
        self._done = anyio.Event()
        # Values are pruned once after the lanes start.
        self._values_unpruned = True
        self.resource_release = _ExecutionResourceRelease()
        self._group: TaskGroup | None = None

    def _wake(self) -> None:
        try:
            self._wake_send.send_nowait(None)
        except anyio.WouldBlock:
            pass

    async def _snapshot(self) -> ContextState:
        state = await self._contexts.snapshot(self.context_id)
        if state.record.context_id != self.context_id:
            raise ValueError("Context state belongs to another Context")
        return state

    async def _supervised_state(self) -> ContextState:
        """What supervision reads: current state while nothing runs.

        A Context with an admitted inference loads its history; one without
        is supervised from current state, and the maintenance that needs
        history waits until the history is loaded.
        """
        state = await self._contexts.current(self.context_id)
        if state.record.context_id != self.context_id:
            raise ValueError("Context state belongs to another Context")
        if (
            not state.holds_whole_history
            and state.code_runs.active_inference() is not None
        ):
            return await self._snapshot()
        return state

    async def _submit(self, command: Command) -> AppendReceipt:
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
                        "A receipt requires its exact canonical terminal Message once"
                    )
                return receipt
            except Exception as error:
                if first_error is None:
                    first_error = error
        if first_error is None:
            raise RuntimeError("The command retry budget did not execute")
        raise first_error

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

    async def _close_retired_runs(self) -> None:
        """End what retired Runs left open, then tell what those delivered.

        Each pass commits what committed state still needs, so the closure
        finishes after any stop; a Context whose retired Runs have all ended
        reads nothing more. Only the Runs this open ended are told, once.
        """

        current = await self._contexts.current(self.context_id)
        if not needs_closure(current):
            return
        unended = frozenset(run.invocation.run_id for run in open_runs(current))
        for _ in range(_CLOSURE_PASSES):
            if not needs_closure(await self._contexts.current(self.context_id)):
                break
            commands = legacy_closure(
                await self._snapshot(),
                occurred_at=self._clock(),
                operation_recovery=self._operation_recovery,
            )
            if not commands:
                break
            for command in commands:
                await self._submit_retry(command)
        else:
            raise RuntimeError("Retired Runs did not close")
        if self._complete_retired_runs is not None and unended:
            await self._complete_retired_runs(
                await self._contexts.current(self.context_id), unended
            )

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
        return await self._supervised_state()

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
            self._code_windows.inference_stopped(self.context_id)
            self._wake()

    async def _request_controlled(self, state: ContextState) -> bool:
        """Pause or cancel the inference an operator controlled, if still due."""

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

    async def _reconcile(self, state: ContextState) -> None:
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
            return
        if await self._request_controlled(state):
            return
        # A publishing executor may have written its generation before committing
        # the terminal fact. Reclaim only between dispatches.
        # Generation retention and value pruning read history: a settled
        # Context supervised from current state does them once its history
        # is loaded for another reason.
        if self._dispatching is None and not isinstance(state, CurrentContextState):
            async with self._code_value_lock:
                current = await self._contexts.current(self.context_id)
                if (
                    self._dispatching is None
                    and not isinstance(current, CurrentContextState)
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
        state = await self._supervised_state()
        if self._dispatching is not None or self._stopping:
            return
        active = state.code_runs.active_inference()
        if active is None or state.record.lifecycle is not ContextLifecycle.OPEN:
            return
        execute = self._execute_inference
        try:
            execution = await self._configurations.inference_execution(
                state, active.origin.operation_id
            )
        except (LookupError, ValueError) as error:
            await self._fail_inference(active, error)
            return
        group = self._group
        if group is None:
            raise RuntimeError("Context inference has no lifetime")
        if self._stopping or provider_stop_marked():
            return
        current = await self._supervised_state()
        selected = current.code_runs.active_inference()
        if (
            selected is None
            or selected.origin.operation_id != active.origin.operation_id
            or self._stopping
            or provider_stop_marked()
        ):
            return
        self._dispatching = active.admission_message_id
        group.start_soon(self._dispatch_context_inference, execute, current, execution)

    async def _prune_values(self, state: ContextState) -> None:
        """Delete values no committed record references, once after the lanes start.

        Only the Context's CodeRuns and unsettled Operations write a value before committing the record that references it, and an
        unactivated creation still reads its prepared input. While none of
        them can be in flight no live writer owns an unreferenced value.
        """

        if (
            not self._values_unpruned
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
                removed = await to_thread.run_sync(
                    repository.discard, discardable_value_digests(state, retained)
                )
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

    async def _reconcile_code_effects(
        self,
        state: ContextState,
        claim: CodeRunClaim,
        *,
        process_lives: bool,
        host_lives: bool = True,
    ) -> None:
        """Settle what this CodeRun left unsettled and nothing still runs.

        A Handle whose work goes on records its own end, however its code
        ended: the Host's own work always, work the Agent's process runs
        while that process `process_lives`, and a setup code began while the
        Host that runs it `host_lives`. A call that waits for an approval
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
                and not (host_lives and is_code_setup_call(operation))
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
                await self._configurations.with_request_configuration(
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
        state = await self._contexts.current(self.context_id)
        submission = state.code_runs.submission(settlement.claim.code_run_id)
        if settlement.outcome is CodeRunOutcome.INTERRUPTED:
            if (
                submission is not None
                and submission.origin is CodeRunOrigin.SUBSCRIPTION
            ):
                # The model submitted no such code in its work, so only this
                # says what the firing was to do.
                settlement = settlement.model_copy(
                    update={
                        "detail": f"{settlement.detail}{FIRING_CODE_FOLLOWS}"
                        f"{submission.canonical_code}"
                    }
                )
        command_id = code_run_settlement_command_id(settlement.claim.claim_id)
        message_id = derive_message_id(command_id, 0)
        origin = None if submission is None else submission.inference_origin
        # Held until the settlement commits, so a window closing meanwhile
        # reads it afterwards, as claimed inline or as background code.
        async with self._code_windows.settling(
            self.context_id,
            None if origin is None else origin.operation_id,
            None if submission is None else submission.inference_turn,
        ) as awaited:
            await self._submit_retry(
                Command(
                    command_id=command_id,
                    name=SETTLE_CODE_RUN,
                    data=SettleCodeRun(
                        message_id=message_id,
                        occurred_at=self._clock(),
                        source=_SOURCE,
                        settlement=settlement,
                        awaited=awaited,
                        progress_limit=self._execution.max_code_runs_without_progress,
                        namespace=None
                        if namespace is None
                        else namespace.model_dump(mode="json"),
                    ),
                ),
                required_message_id=message_id,
            )
        if settlement.outcome is CodeRunOutcome.FAILED:
            logger.warning(
                "CodeRun failed; context_id={} code_run_id={} cause={}",
                self.context_id,
                settlement.claim.code_run_id,
                " ".join(settlement.detail.split()) or "unstated",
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

    async def _authority_changed_since(
        self, before: ContextState, policy: CurrentFilePolicy | None
    ) -> bool:
        """Whether what a start read of its Context's authority is out of date.

        ``policy`` is the File policy it read, None when it read none.
        """

        try:
            now = await self._contexts.current(self.context_id)
            if now.record.declarations != before.record.declarations:
                return True
            return (
                policy is not None
                and await self._configurations.runtime_file_policy(now) != policy
            )
        except (ContextCommandRefused, ContextRuntimeUnavailableError, PermissionError):
            return False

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
        wider one. A process of its own follows once nothing runs. A process
        that ended runs no more code: the next code waits until the code it
        interrupted has left, then opens a fresh one.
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
                                await execute.reconcile_sessions()
                                reclaim = self._code_capacity.idle(self.context_id)
                                try:
                                    with anyio.move_on_after(idle_seconds) as idle:
                                        await _receive_unless(subscription, reclaim)
                                finally:
                                    self._code_capacity.busy(self.context_id)
                                if (
                                    idle.cancelled_caught or reclaim.is_set()
                                ) and not self._code_running:
                                    state = await self._contexts.current(
                                        self.context_id
                                    )
                                    if any(
                                        operation.phase is not OperationPhase.SETTLED
                                        for operation in state.current_operations.operations
                                    ):
                                        continue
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
                            state = (
                                await self._configurations.with_request_configuration(
                                    state, submitting_request(state, submission)
                                )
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
                                    started=False,
                                )
                            )
                            continue
                        opened: ExecuteCodeRun | None = None
                        while opened is None:
                            current: CurrentFilePolicy | None = None
                            try:
                                state = await self._contexts.current(self.context_id)
                                current = (
                                    await self._configurations.runtime_file_policy(
                                        state
                                    )
                                )
                                file_policy = with_run_security(current, security)
                                process_policy = with_run_security(
                                    current, resident_security
                                )
                                if execute is not None and not execute.accepts_code:
                                    # Its code is still listed while it settles.
                                    await self._running_code_left()
                                    await residency.aclose()
                                    execute = None
                                    # The authority may have changed meanwhile.
                                    continue
                                if execute is not None and (
                                    resident_policy is None
                                    or not process_policy.keeps_authority_of(
                                        resident_policy
                                    )
                                    or (
                                        not self._code_running
                                        and (
                                            self._code_residency_broken
                                            or file_policy.lineage.sandbox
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
                                    await self._running_code_left()
                                    await residency.aclose()
                                    execute = None
                                if execute is None:
                                    resident_security = security
                                    process_policy = file_policy
                                resident_policy = process_policy
                                if await self._cancel_obsolete_code_claim(claim):
                                    break
                                if execute is None:
                                    await residency.enter_async_context(
                                        self._code_capacity.hold(self.context_id)
                                    )
                                    execute = await residency.enter_async_context(
                                        factory(submission, file_policy=file_policy)
                                    )
                                    self._code_residency_broken = False
                                if await self._cancel_obsolete_code_claim(claim):
                                    break
                                opened = execute
                            except Exception as error:
                                changed = await self._authority_changed_since(
                                    state, current
                                )
                                if not (changed and execute is not None):
                                    await residency.aclose()
                                    execute = None
                                if await self._cancel_obsolete_code_claim(claim):
                                    break
                                if changed:
                                    # The start read an authority that has since
                                    # changed: this code starts under the new
                                    # one, in the process that still runs or in
                                    # a new one.
                                    continue
                                logger.opt(exception=error).error(
                                    "Code residency could not open for claim: {}",
                                    claim.claim_id,
                                )
                                await self._settle_code_run(
                                    CodeRunSettlement(
                                        claim=claim,
                                        outcome=CodeRunOutcome.INTERRUPTED,
                                        detail=_start_failure_detail(error),
                                        started=False,
                                    )
                                )
                                break
                        if opened is None:
                            continue
                        active = _RunningCode(
                            claim=claim,
                            control_revision=control_revision,
                            policy=file_policy,
                            security=security,
                            execute=opened,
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
        await self._running_code_left()

    async def _running_code_left(self) -> None:
        """Wait until no CodeRun is listed.

        A CodeRun leaves after its settlement committed, so the log need not
        advance again when it does.
        """

        while self._code_running:
            self._code_ended = anyio.Event()
            await self._code_ended.wait()

    async def _run_code(
        self, active: _RunningCode, submission: CodeRunSubmission
    ) -> None:
        """Run one CodeRun to its single settlement."""

        claim = active.claim
        settled = False
        settling = False
        stopped_detail = _PROCESS_STOPPED

        async def settle(
            settlement: CodeRunSettlement,
            *,
            namespace: AgentDataPlaneNamespaceObservation | None = None,
        ) -> None:
            nonlocal settled, settling
            settling = True
            if settlement.claim != claim:
                raise ValueError("Code executor returned another claim")
            interrupted = settlement.outcome is CodeRunOutcome.INTERRUPTED
            if (
                settlement.outcome is CodeRunOutcome.CANCELLED or interrupted
            ) and active.cancellation_detail is not None:
                # A cancelling CodeRun settles cancelled, even when its
                # process died before the cancellation reached its end.
                settlement = settlement.model_copy(
                    update={
                        "outcome": CodeRunOutcome.CANCELLED,
                        "detail": active.cancellation_detail,
                        "exception_type": None,
                    }
                )
            elif interrupted and provider_stop_marked():
                settlement = settlement.model_copy(update={"stopped_by_host": True})
            if interrupted:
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
                        process_lives=not interrupted,
                    )
                await self._settle_code_run(settlement, namespace=namespace)
            settled = True

        death: str | None = None
        try:
            async with anyio.create_task_group() as watchers:
                watchers.start_soon(self._enforce_code_cancellation, active, settle)
                watchers.start_soon(self._remind_code_progress, active, submission)
                watchers.start_soon(self._tell_blocked_loop, active, submission)
                with active.scope:
                    await self._observe_code_cancellation()
                    try:
                        await active.execute(submission, claim, settle)
                    except SandboxCrashError as crash:
                        # Publication can lose the sandbox after its code ran.
                        # Preserve the known cause before the task group wraps
                        # it, while still using the existing broken-residency
                        # settlement and reconciliation path.
                        death = code_run_death_type(crash)
                        stopped_detail = (
                            code_run_peer_loss_detail(crash) or stopped_detail
                        )
                        raise
                watchers.cancel_scope.cancel()
        except Exception as error:
            logger.exception("Code executor lost its claim: {}", claim.claim_id)
            if settling:
                # The code ended, but the Runtime could not record how: the
                # settlement says so instead of a process stop that did not
                # happen.
                stopped_detail = (
                    "The Runtime could not record this CodeRun's settlement, so "
                    f"its result is lost: {_root_cause(error)}"
                )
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
                    if provider_stop_marked() and stopped_detail == _PROCESS_STOPPED:
                        # The Host's stop ended the process, not the code.
                        stopped_detail, death = _HOST_STOPPED, None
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
                                exception_type=None if cancelled else death,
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

    async def _tell_blocked_loop(
        self, active: _RunningCode, submission: CodeRunSubmission
    ) -> None:
        """Tell the model, once per episode, that this CodeRun blocks the loop.

        The sandbox's monitor names the CodeRun whose synchronous code holds
        the event loop past the threshold; every other CodeRun in the process
        is stalled behind it until it yields.
        """

        claim = active.claim
        started = anyio.current_time()
        episode = 0
        told = False
        while True:
            await anyio.sleep(_CODE_LOOP_POLL_SECONDS)
            try:
                block = active.execute.loop_block()
            except Exception:
                block = None
            if block is None or block.token != str(claim.claim_id):
                told = False
                continue
            # Code already being cancelled is ending; it needs no decision.
            if told or active.cancel_requested.is_set():
                continue
            told = True
            episode += 1
            command_id = CommandId(
                derive_intent_digest(
                    _CODE_LOOP_BLOCKED_INTENT, str(claim.claim_id), str(episode)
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
                                ordinal=episode,
                                elapsed_seconds=anyio.current_time() - started,
                                title=submission.title,
                                stopped_at=block.stopped_at,
                                blocked_loop_seconds=block.blocked_seconds,
                            ),
                        ),
                    ),
                    required_message_id=message_id,
                )
            except ContextCommandRefused:
                return

    async def _enforce_code_cancellation(
        self, active: _RunningCode, settle: SettleCodeRunCallback
    ) -> None:
        """Cancel a CodeRun in its process, then abandon it if it does not end.

        Code its process was never sent stays unsent and settles at once; the
        process goes on.
        """

        await active.cancel_requested.wait()
        try:
            if not await active.execute.cancel(active.claim):
                active.scope.cancel()
                await settle(
                    CodeRunSettlement(
                        claim=active.claim,
                        outcome=CodeRunOutcome.CANCELLED,
                        detail=active.cancellation_detail or "",
                        started=False,
                    )
                )
                return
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

    async def _recover(self) -> None:
        """Settle everything the last lifetime of these lanes left running."""

        await self._close_retired_runs()
        state = await self._supervised_state()
        if state.code_runs.running:
            positions = read_code_run_positions(
                context_runtime_artifacts_root(self._instance_root, self.context_id)
            )
            for claim in state.code_runs.running:
                await self._reconcile_code_effects(
                    state, claim, process_lives=False, host_lives=False
                )
                await self._settle_code_run(
                    CodeRunSettlement(
                        claim=claim,
                        outcome=CodeRunOutcome.INTERRUPTED,
                        detail=_HOST_STOPPED,
                        stopped_at=positions.get(str(claim.claim_id)),
                    )
                )
        await self._settle_lost_code_calls(state)
        await self._end_interrupted_maintenance()

    async def run(
        self, *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED
    ) -> None:
        try:
            # A Context whose owner cannot open again refuses the subscription;
            # the loop still ends, so a stop waiting on it returns.
            subscription = self._contexts.subscribe(self.context_id)
        except BaseException:
            # Nothing was acquired, so nothing is left to release.
            self.resource_release.outcome = Success(None)
            self._done.set()
            raise
        try:
            # Subscribe first, then recover exactly the current materialized state.
            # Each settlement commits alone; admitting before the last one
            # would start one inference per thing the last Host left running.
            if self._admission is not None:
                self._admission.hold_admission(self.context_id)
            try:
                await self._recover()
            finally:
                if self._admission is not None:
                    self._admission.release_admission(self.context_id)
            async with anyio.create_task_group() as group:
                self._group = group
                group.start_soon(self._watch, subscription)
                if self._code_runtime_factory is not None:
                    group.start_soon(self._run_code_queue, self._code_runtime_factory)
                if self._continue_code_calls is not None:
                    group.start_soon(self._continue_calls, self._continue_code_calls)
                if self._admission is not None:
                    # What was held back commits nothing more, so nothing else
                    # dispatches it.
                    group.start_soon(
                        self._admission.dispatch_pending_context_conversation,
                        self.context_id,
                    )
                task_status.started()
                while True:
                    with anyio.CancelScope() as reconcile:
                        self._reconcile_scope = reconcile
                        if self._abandon_reconcile:
                            reconcile.cancel()
                        await self._reconcile(await self._supervised_state())
                    self._reconcile_scope = None
                    if self._stopping and self._dispatching is None:
                        break
                    await self._wake_receive.receive()
                group.cancel_scope.cancel()
        finally:
            self._group = None
            try:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()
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
            if self._group is not None and not abandon_reconcile:
                self._group.cancel_scope.deadline = (
                    anyio.current_time()
                    + self._execution.cancellation_escalation_seconds
                )
        if not self._done.is_set():
            self._wake()
        await self._done.wait()


class _StartRecorder(TaskStatus[None]):
    """Forward a Context task's start, remembering whether it happened.

    Only the first task of a Context reports to the caller of `start`; a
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


class ContextScheduler:
    """One task per open Context in one Host task group, each with its own failure scope."""

    def __init__(
        self,
        *,
        contexts: ExecutionContexts,
        configurations: ExecutionConfigurations,
        complete_retired_runs: RetiredRunCompletion | None = None,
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
        execute_inference: ExecuteContextInference,
        code_windows: CodeWindows | None = None,
        admission: AdmissionHold | None = None,
    ) -> None:
        self._contexts = contexts
        self._admission = admission
        # Shared with the inferences of this Host: a settlement asks whether
        # its inference still waits for it.
        self._code_windows = CodeWindows() if code_windows is None else code_windows
        self._diagnostics = diagnostics
        self._restart_policy = restart_policy
        self._configurations = configurations
        self._complete_retired_runs = complete_retired_runs
        self._instance_root = instance_root
        self._clock = clock
        self._execution = execution_config
        self._operation_recovery = operation_recovery
        self._code_runtime_factory = code_runtime_factory
        self._code_work = code_work
        self._continue_code_calls = continue_code_calls
        self._execute_inference = execute_inference
        self._residency = residency_config
        self._code_capacity = CodeResidencyPool(residency_config.max_resident_tasks)
        self._lanes: dict[ContextId, ContextLanes] = {}
        self._faults: dict[ContextId, Exception] = {}
        self._resource_releases: dict[ContextId, _ExecutionResourceRelease] = {}
        self._locks: dict[ContextId, anyio.Lock] = {}
        self._group: TaskGroup | None = None
        self._lifetime: AbstractAsyncContextManager[ContextScheduler] | None = None

    async def __aenter__(self) -> ContextScheduler:
        if self._lifetime is not None:
            raise RuntimeError("Context scheduler lifetime is already open")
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
            raise RuntimeError("Context scheduler lifetime is not open")
        try:
            return await lifetime.__aexit__(exc_type, exc, traceback)
        finally:
            self._lifetime = None

    async def start(self, context_id: ContextId) -> None:
        group = self._group
        if group is None:
            raise RuntimeError("Context scheduler lifetime is not open")
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            fault = self._faults.get(context_id)
            if fault is not None:
                raise RuntimeError(
                    f"Context execution is unavailable: {context_id}"
                ) from fault
            existing = self._lanes.get(context_id)
            if existing is not None and not existing._stopping:
                return
            if existing is not None:
                await existing.stop()
                fault = self._faults.get(context_id)
                if fault is not None:
                    raise RuntimeError(
                        f"Context execution is unavailable: {context_id}"
                    ) from fault
                if self._lanes.get(context_id) is existing:
                    self._lanes.pop(context_id)
            lanes = self._new_lanes(context_id)
            try:
                await group.start(self._serve, lanes)
            except BaseException:
                self._lanes.pop(context_id, None)
                raise

    def _new_lanes(self, context_id: ContextId) -> ContextLanes:
        lanes = ContextLanes(
            context_id=context_id,
            contexts=self._contexts,
            configurations=self._configurations,
            complete_retired_runs=self._complete_retired_runs,
            instance_root=self._instance_root,
            clock=self._clock,
            execution_config=self._execution,
            residency_config=self._residency,
            code_capacity=self._code_capacity,
            code_runtime_factory=self._code_runtime_factory,
            code_work=self._code_work,
            continue_code_calls=self._continue_code_calls,
            execute_inference=self._execute_inference,
            code_windows=self._code_windows,
            admission=self._admission,
            operation_recovery=self._operation_recovery,
        )
        self._resource_releases[context_id] = lanes.resource_release
        self._lanes[context_id] = lanes
        return lanes

    async def _serve(
        self, lanes: ContextLanes, *, task_status: TaskStatus[None]
    ) -> None:
        """Run one Context's lanes, replacing a crashed one up to the restart bound.

        A task that fails after it started records a diagnostic for its Context
        and is replaced after the restart policy's doubling delay;
        reconciliation is idempotent from committed state, so the new task
        recovers what the old one left. A failure before the first start, a
        stop requested meanwhile, a replacement that cannot be built, or
        failures past the bound leave the
        Context's execution isolated as unavailable, which the last diagnostic
        states. Other Contexts are never affected.
        """

        policy = self._restart_policy
        context_id = lanes.context_id
        started = _StartRecorder(task_status)
        failures = 0
        try:
            while True:
                began_at = anyio.current_time()
                try:
                    await lanes.run(task_status=started)
                    break
                except Exception as error:
                    if anyio.current_time() - began_at >= policy.stable_seconds:
                        failures = 0
                    failures += 1
                    restart = (
                        started.fired
                        and not lanes._stopping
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
                if lanes._stopping or self._lanes.get(context_id) is not lanes:
                    break
                try:
                    replacement = self._new_lanes(context_id)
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
                lanes = replacement
        finally:
            if self._lanes.get(context_id) is lanes:
                self._lanes.pop(context_id)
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
        """State one Context task failure once, and what happens next."""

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
                    f"Context execution stopped ({type(error).__name__}); {outcome}"
                ),
            )
        )

    async def stop(self, context_id: ContextId) -> None:
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            lanes = self._lanes.get(context_id)
            if lanes is None:
                return
            await lanes.stop()
            fault = self._faults.get(context_id)
            if fault is not None:
                raise RuntimeError(f"Context execution failed: {context_id}") from fault

    async def quiesce(self, context_id: ContextId) -> None:
        """Join execution and require its independently recorded resource release.

        Callers hold the admission coordinator, which reconciliation also takes.
        """
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            lanes = self._lanes.get(context_id)
            if lanes is not None:
                await lanes.stop(abandon_reconcile=True)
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
                for lanes in tuple(self._lanes.values()):
                    running = tuple(lanes._code_running.values())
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
                        await lanes._observe_code_cancellation()
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ContextScheduler]:
        if self._group is not None:
            raise RuntimeError("Context scheduler lifetime is already open")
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
                    for context_id in tuple(self._lanes):
                        try:
                            await self.stop(context_id)
                        except Exception as error:
                            failures.append(error)
                self._group = None
                group.cancel_scope.cancel()
                if failures:
                    raise ExceptionGroup("Context execution shutdown failed", failures)
