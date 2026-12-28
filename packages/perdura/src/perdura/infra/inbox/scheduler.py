"""One task per open Context runs its inference and its code from committed state.

Each Context has an inference lane, which dispatches the admitted inference,
and a code lane, which claims submitted CodeRuns and runs them beside each
other in one resident process. What retired Runs left open is closed once
when a Context's task starts."""

from __future__ import annotations

import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import Protocol

import anyio
from anyio.abc import TaskGroup, TaskStatus
from loguru import logger
from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
)
from perdura.abi.execution.syscall_wait import bind_wait_for_others
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.observability import ContextOwnerFailure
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
from perdura.app.event_pause import tell_damage
from perdura.app.im_setup_restart import is_code_setup_call
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    discard_staged_download,
)
from perdura.infra.process.exhausted_resource import (
    TRY_AGAIN_SECONDS,
    failure_to_try_again,
)
from perdura.infra.runtime.code_residency_pool import CodeResidencyPool
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ObserverRestartPolicy,
)
from perdura.infra.runtime.execution.code_run_sandbox import (
    code_run_death_type,
    code_run_peer_loss_detail,
)
from perdura.infra.runtime.open_connections import OpenConnections
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CodeRunLoopBlock,
    CodeRunTaskFailure,
    read_code_run_positions,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.infra.runtime.sandbox.process_ipc import CallPlace, TellTaskFailure
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.config import ExecutionConfig, ResidencyConfig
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
from perdura.kernel.context.code_run_primitives import CodeRunStopPoint
from perdura.kernel.context.code_run_state import (
    CODE_RUN_GOAL_CHANGED,
    FIRING_CODE_FOLLOWS,
    FIRING_EVENT_FOLLOWS,
    CodeRunClaim,
    CodeRunLimit,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStillRunning,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceExecution,
    InferencePhase,
    code_run_id_of,
    code_run_submitter,
    ended_without_result,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.firing_rows import startable_firings
from perdura.kernel.context.events.models import EventActionId, HeldSubscription
from perdura.kernel.context.events.occurrences import EventFiringDispatchRefused
from perdura.kernel.context.events.projections import firing_notify
from perdura.kernel.context.events.registration import (
    cancelled_commands_program,
    canonical_action_program,
    readable_action,
)
from perdura.kernel.context.events.subscription_reads import sound_subscription
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.flag_rows import (
    limit_beside_running_code,
    submitted_flags,
)
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.lane_rows import (
    LaneWork,
    controlled_inference,
    interrupted_maintenance,
    lane_work,
    open_calls,
)
from perdura.kernel.context.lost_inferences import inference_to_release
from perdura.kernel.context.namespace_rows import namespace_lineage
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.open_code import open_code_run
from perdura.kernel.context.reads import ContextReads, ContextRows, StandingQuestion
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    EVENT_OCCURRENCE,
    OPERATION,
    active_inference,
)
from perdura.kernel.context.submitted_code import readable_code_of
from perdura.kernel.context.workspace_grants import (
    CONTEXT_WORKSPACE_GRANT_REVOKED,
    ContextWorkspaceGrantRevoked,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceLineageEntry,
    dump_namespace,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.observation_deltas import code_head_call
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
)
from perdura.kernel.execution.sandbox_errors import (
    CodeCannotStart,
    SandboxCrashError,
    error_category,
)
from perdura.kernel.inbox.claims import ended_by_cancel, goal_revision
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    MessageLogPage,
    StoredRowInvalid,
)
from perdura.kernel.messaging.rows import RowPage
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.failure import InferenceRequestFailed, RunFailure
from perdura.kernel.run.runtime_projection import (
    instance_flags,
    narrower_sandbox,
    with_run_security,
)
from perdura.kernel.syscall.interrupted_operation_recovery import (
    InterruptedOperationRecovery,
    settle_interrupted_operation,
)
from perdura.kernel.syscall.operation_rows import calls_left_by_code, outlived_its_code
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
from perdura.primitive.text import clip_cell
from returns.result import Failure, Result, Success

# The Agent reads this as the cause of what could not go on.
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-execution"),
)


def _start_failure_detail(error: Exception) -> str:
    """What the Agent is told when its code's process could not start.

    A cause that has no words for its Agent stays in the log.
    """

    if isinstance(error, CodeCannotStart):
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


class ExecutionContexts(ContextReads, Protocol):
    async def now(self, context_id: ContextId) -> ContextNow: ...
    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...
    def subscribe_changes(self) -> ContextChangeSubscription: ...
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ExecutionConfigurations(Protocol):
    async def runtime_file_authority(
        self, context_id: ContextId
    ) -> tuple[ContextNow, CurrentFilePolicy]: ...

    async def runtime_file_policy(self, state: ContextNow) -> CurrentFilePolicy: ...

    async def require_context_access(self, context_id: ContextId) -> None: ...

    async def prepare_configuration(
        self, configuration: ResolvedContext
    ) -> BuiltContext: ...

    async def inference_execution(
        self, context_id: ContextId, inference_id: OperationId
    ) -> InferenceExecution: ...


# How often the Host reads whether a CodeRun's synchronous code holds the loop.
_CODE_LOOP_POLL_SECONDS = 1.0
_FAILURE_QUIET_SECONDS = 30.0
_CODE_CONTEXT_CLOSING = "The Context is closing"
_PROCESS_STOPPED = "The CodeRun process stopped"
_HOST_STOPPED = "The Host stopped while this CodeRun ran"
_OPERATOR_CANCELLED = "The operator cancelled this CodeRun"
_HOST_STOPPED_FIRST = "The Host stopped before this code started"
_CONTEXT_STOPPED_FIRST = "The Agent stopped before this code started"
# What an interrupted action says of its event: a webhook may carry a long body.
_EVENT_CHARS = 2_000
_REVOCATION_PAGE = 64
_GOAL_AND_FIRINGS = StandingQuestion(
    lambda rows: (goal_revision(rows), startable_firings(rows, limit=64))
)


@dataclass(frozen=True)
class _TakenBack:
    """A task permission a person took back, and where the log says so."""

    position: LogPosition
    entry: AlwaysAllowEntry


@dataclass(frozen=True)
class _AuthorityRead:
    """The policy as of a log position, and what was taken back before it."""

    policy: CurrentFilePolicy
    position: LogPosition
    taken_back: tuple[_TakenBack, ...]


@dataclass
class _HeldAuthority:
    """What a CodeRun or the resident process may hold open.

    It is the widest authority it had so far under its own flags, as of a log
    position: something widened counts as held from then on, so taking it back
    is a narrowing.
    """

    policy: CurrentFilePolicy
    security: RequestFlags
    position: LogPosition

    def kept_by(
        self, current: CurrentFilePolicy, taken_back: tuple[_TakenBack, ...]
    ) -> bool:
        return with_run_security(current, self.security).keeps_authority_of(
            self.policy,
            frozenset(
                item.entry for item in taken_back if item.position > self.position
            ),
        )

    def widen(self, current: CurrentFilePolicy, position: LogPosition) -> None:
        self.policy = with_run_security(current, self.security)
        self.position = position


@dataclass
class _RunningCode:
    claim: CodeRunClaim
    submission: CodeRunSubmission
    authority: _HeldAuthority
    execute: ExecuteCodeRun
    started: float = field(default_factory=anyio.current_time)
    reminder_ordinal: int = 0
    failure_ready: anyio.Event = field(default_factory=anyio.Event)
    pending_failure: CodeRunTaskFailure | None = None
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    cancel_requested: anyio.Event = field(default_factory=anyio.Event)
    cancellation_detail: str | None = None
    # Its open calls that wait for what others do.
    waiting: set[object] = field(default_factory=set)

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

    def bind_code_handlers(
        self, place: CallPlace, tell_task_failure: TellTaskFailure
    ) -> None:
        """Route each call and task failure to the owning Context."""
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

    async def is_current(self, state: ContextNow) -> bool:
        """Whether a process started now would have the same Tools and time zone."""
        ...

    async def memory_bytes(self) -> int:
        """What the process and those it started hold in memory now."""
        ...

    async def reconcile_sessions(self) -> None:
        """Release sessions no committed namespace references when safe."""
        ...


class CodeRunRuntimeFactory(Protocol):
    def __call__(
        self, first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AbstractAsyncContextManager[ExecuteCodeRun]: ...


class CodeRunHandleWork(Protocol):
    """The Operations and sessions of code, which outlive its CodeRun and process."""

    def owns(self, context_id: ContextId, operation_id: OperationId) -> bool: ...

    async def close_sessions(self, context_id: ContextId) -> None:
        """Close every shell, browser and MCP session the Context's code opened."""
        ...

    async def release_run(self, context_id: ContextId, run_id: RunId) -> None: ...
    async def release_context(self, context_id: ContextId) -> None: ...


class ContinueCodeCalls(Protocol):
    """Finish the calls of ended code that a person decided on."""

    async def __call__(self, context_id: ContextId) -> None: ...


class ExecuteContextInference(Protocol):
    async def __call__(
        self, context_id: ContextId, execution: InferenceExecution
    ) -> None: ...


class AdmissionHold(Protocol):
    """Holds inference admission for a Context while its code is recovered."""

    def hold_admission(self, context_id: ContextId) -> None: ...
    def release_admission(self, context_id: ContextId) -> None: ...
    def cannot_answer(
        self, context_id: ContextId, error: ContextRuntimeUnavailableError
    ) -> None: ...
    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None: ...


class ReleasedResults(Protocol):
    """Tell a creator what a released build's child delivered before it stopped."""

    async def __call__(self, child_id: ContextId) -> None: ...


@dataclass
class _ExecutionResourceRelease:
    outcome: Result[None, BaseException] | None = None


def _may_run(claim: CodeRunClaim, work: LaneWork) -> bool:
    """Whether the Context is still open for this code, under the same goal."""

    return (
        work.now.record.lifecycle is ContextLifecycle.OPEN
        and claim.goal_revision == work.goal_revision
    )


async def _receive_unless(
    subscription: ContextLogAdvanceSubscription, *stops: anyio.Event
) -> bool:
    """Wait for the next log advance, or until one of `stops` is set.

    It returns whether it received an advance.
    """

    received = False
    async with _unless(*stops):
        await subscription.receive()
        received = True
    return received


@asynccontextmanager
async def _unless(*stops: anyio.Event) -> AsyncIterator[None]:
    """Leave what runs here as soon as one of `stops` is set."""

    async with anyio.create_task_group() as waiting:

        async def watch(stop: anyio.Event) -> None:
            await stop.wait()
            waiting.cancel_scope.cancel()

        for stop in stops:
            waiting.start_soon(watch, stop)
        yield
        waiting.cancel_scope.cancel()


class ContextLanes:
    """One Context's inference lane and code lane; durable state stays in its Actor."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        contexts: ExecutionContexts,
        configurations: ExecutionConfigurations,
        released_results: ReleasedResults | None = None,
        instance_root: Path,
        clock: Callable[[], OccurredAt],
        execution_config: ExecutionConfig,
        residency_config: ResidencyConfig,
        code_capacity: CodeResidencyPool,
        operation_recovery: InterruptedOperationRecovery = settle_interrupted_operation,
        code_runtime_factory: CodeRunRuntimeFactory | None = None,
        code_work: CodeRunHandleWork | None = None,
        connections: OpenConnections | None = None,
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
        self._released_results = released_results
        self._instance_root = instance_root
        self._generations = FilesystemNamespaceGenerationStore(instance_root)
        self._clock = clock
        self._execution = execution_config
        self._residency = residency_config
        self._code_capacity = code_capacity
        self._operation_recovery = operation_recovery
        self._code_runtime_factory = code_runtime_factory
        self._code_work = code_work
        self._connections = connections
        self._continue_code_calls = continue_code_calls
        self._execute_inference = execute_inference
        self._wake_send, self._wake_receive = anyio.create_memory_object_stream[None](1)
        self._code_value_lock = anyio.Lock()
        self._code_observation_lock = anyio.Lock()
        self._code_running: dict[MessageId, _RunningCode] = {}
        self._held_runs: set[RunId] = set()
        self._code_ended = anyio.Event()
        # One of its calls or its next code at a time asks for the place.
        self._place_asked = anyio.Lock()
        self._code_residency_broken = False
        # What the resident process may hold, under the flags it opened with.
        self._resident: _HeldAuthority | None = None
        # An ancestor or the Instance changed what this Context may do.
        self._authority_changed = anyio.Event()
        self._dispatching: MessageId | None = None
        self._inference_dispatch: tuple[OperationId, anyio.CancelScope] | None = None
        self._stopping = False
        # Reconciliation takes the admission hold, so a stop requested by that
        # hold's owner abandons it instead of waiting on itself.
        self._abandon_reconcile = False
        self._reconcile_scope: anyio.CancelScope | None = None
        # Admission is not a Step. Stop cancels only this wait.
        self._done = anyio.Event()
        # Once after the lanes start, the Agent hears which subscriptions an
        # update cancelled.
        self._cancelled_unnamed = True
        self.resource_release = _ExecutionResourceRelease()
        self._group: TaskGroup | None = None

    def _wake(self) -> None:
        try:
            self._wake_send.send_nowait(None)
        except anyio.WouldBlock:
            pass

    async def _read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._contexts.read(self.context_id, question)

    async def _work(self) -> LaneWork:
        return await self._read(lane_work)

    async def _is_active(self, admission: InferenceAdmission) -> bool:
        active = await self._read(active_inference)
        return (
            active is not None
            and active.origin.operation_id == admission.origin.operation_id
        )

    async def _settle_call(self, operation: NativeOperationRecord) -> None:
        """Record how a call ended that nothing runs any more."""

        decision = self._operation_recovery(operation, occurred_at=self._clock())
        if decision.command is not None:
            await discard_staged_download(
                self._instance_root, self.context_id, operation.operation_id
            )
            await self._submit_end(
                decision.command,
                lambda rows: (
                    (now := rows.get(OPERATION, str(operation.operation_id)))
                    is not None
                    and now.outcome is not None
                ),
            )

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

    async def _submit_end(
        self, command: Command, has_ended: Callable[[ContextRows], bool]
    ) -> None:
        """End what the lane found open, unless something else ended it since.

        A close, a control or the work itself may end it between the read and
        this command. Whoever ended it has decided how.
        """

        try:
            await self._submit_retry(command)
        except ValueError:
            if not await self._read(has_ended):
                raise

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
        inference_id = admission.origin.operation_id
        await self._submit_end(
            Command(
                command_id=command_id,
                name=TERMINATE_INFERENCE,
                data=TerminateInference(
                    context_id=self.context_id,
                    inference_id=inference_id,
                    phase=phase,
                    failure=failure,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                    source=_SOURCE,
                ),
            ),
            lambda rows: (
                (active := active_inference(rows)) is None
                or active.origin.operation_id != inference_id
            ),
        )

    async def _fail_inference(
        self, admission: InferenceAdmission, error: Exception
    ) -> None:
        """Record why an Inference failed, unless the Host stops.

        The stop takes away what an Inference needs, so a failure after it began
        says nothing of the Inference. It stays queued, and the next Host takes
        it up.
        """

        independent: Exception | None = None
        if isinstance(error, ExceptionGroup):
            # A stop can close one search while a sibling fails independently.
            _, independent = error.split(ProviderRequestStopped)
        request = error if isinstance(error, InferenceRequestFailed) else None
        if provider_stop_marked() and independent is None and request is None:
            logger.info(
                "[context-execution] host stop left a queued inference context_id={} inference_id={} after={!r}",
                self.context_id,
                admission.origin.operation_id,
                error,
            )
            return
        if not await self._is_active(admission):
            return
        summary = str(error)
        if independent is not None:
            summary = f"ExceptionGroup: {_root_cause(independent)}"
        failure = RunFailure(
            category=error_category(independent or error),
            developer=DeveloperDiagnostic(summary=summary),
            agent_sentence=stated_text_sentence(
                None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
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

        active = await self._read(interrupted_maintenance)
        if active is not None:
            await self._fail_inference(
                active,
                RuntimeError(
                    "The Host stopped during this Maintenance; its edits were discarded"
                ),
            )

    async def _dispatch_context_inference(
        self,
        execution: InferenceExecution,
    ) -> None:
        admission = execution.admission
        waits = False
        try:
            with anyio.CancelScope() as scope:
                self._inference_dispatch = (admission.origin.operation_id, scope)
                if not await self._is_active(admission):
                    return
                try:
                    await self._execute_inference(self.context_id, execution)
                    if await self._is_active(admission):
                        raise ValueError(
                            "Inference returned without settling its admitted execution"
                        )
                except Exception as error:
                    try:
                        await self._fail_inference(admission, error)
                    except ContextRuntimeUnavailableError as refusal:
                        waits = self._waits_for_a_damaged_row(refusal)
                        if not waits:
                            raise
        finally:
            self._inference_dispatch = None
            self._dispatching = None
            self._code_windows.inference_stopped(self.context_id)
            if not waits or self._stopping:
                self._wake()

    async def _waiting_for_damaged_rows(
        self, step: Callable[[], Awaitable[None]]
    ) -> bool:
        """Take a step, or leave it to the next change; whether it was taken."""

        try:
            await step()
        except ContextRuntimeUnavailableError as error:
            if not self._waits_for_a_damaged_row(error):
                raise
            return False
        return True

    def _waits_for_a_damaged_row(self, error: ContextRuntimeUnavailableError) -> bool:
        """Whether a row is damaged, so that this Context waits for its next change."""

        if (
            self._admission is None
            or error.record is None
            or error.context_id != self.context_id
        ):
            return False
        self._admission.cannot_answer(self.context_id, error)
        return True

    async def _request_controlled(self, now: ContextNow) -> bool:
        """Pause or cancel the inference an operator controlled, if still due."""

        record = now.record
        if (
            (
                record.control_execution_id is not None
                or record.control_inference_id is not None
            )
            and record.control_message_id is not None
            and record.control_occurred_at is not None
        ):
            admission = await self._read(controlled_inference)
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

    async def _release_ended_runs(self) -> LaneWork:
        held = self._held_runs.copy()
        work = await self._work()
        if self._code_work is None or not held:
            return work
        live = {code_run_submitter(code) for code in work.submitted}
        if work.inference is not None:
            live.add(RunId(str(work.inference.origin.operation_id)))
        for run_id in (held - live) & self._held_runs:
            self._held_runs.remove(run_id)
            with anyio.CancelScope(shield=True):
                await self._code_work.release_run(self.context_id, run_id)
        return work

    async def _reconcile(self) -> None:
        work = await self._release_ended_runs()
        active = work.inference
        if self._inference_dispatch is not None:
            dispatched, scope = self._inference_dispatch
            if active is None or active.origin.operation_id != dispatched:
                scope.cancel()
        if active is not None and active.goal_revision != work.goal_revision:
            # Retained metadata changes before atomic native control can leave a
            # queued admission tied to the previous goal.
            await self._terminate_inference(
                active,
                InferencePhase.CANCELLED,
                anchor=active.admission_message_id,
                occurred_at=self._clock(),
            )
            return
        if await self._request_controlled(work.now):
            return
        # A publishing executor may have written its generation before committing
        # the terminal fact. Reclaim only between dispatches.
        if self._dispatching is None:
            async with self._code_value_lock:
                await self._release_generations()
        work = await self._work()
        if self._dispatching is not None or self._stopping:
            return
        active = work.inference
        if active is None:
            await self._answer_what_was_lost()
        if active is None or work.now.record.lifecycle is not ContextLifecycle.OPEN:
            return
        try:
            execution = await self._configurations.inference_execution(
                self.context_id, active.origin.operation_id
            )
        except (LookupError, ValueError) as error:
            await self._fail_inference(active, error)
            return
        group = self._group
        if group is None:
            raise RuntimeError("Context inference has no lifetime")
        if self._stopping or provider_stop_marked():
            return
        if (
            not await self._is_active(active)
            or self._stopping
            or provider_stop_marked()
        ):
            return
        self._dispatching = active.admission_message_id
        group.start_soon(self._dispatch_context_inference, execution)

    async def _answer_what_was_lost(self) -> None:
        """Let the next Inference take what a damaged one held.

        The result of a lost Inference is refused, so its end commits nothing
        that would start the next one.
        """

        if (
            self._admission is not None
            and self._group is not None
            and await self._read(inference_to_release) is not None
        ):
            self._group.start_soon(
                self._admission.dispatch_pending_context_conversation, self.context_id
            )

    async def _release_generations(self) -> None:
        """Delete the saved namespaces that the newest ones have replaced.

        The caller holds the lock that a claim takes, so no code begins and
        saves another one meanwhile.
        """

        keep = self._residency.namespace_generation_keep

        def kept(rows: ContextRows) -> tuple[NamespaceLineageEntry, ...] | None:
            running = rows.all(CODE_RUN_CLAIM)
            return None if running else namespace_lineage(rows, keep)

        lineage = await self._read(kept)
        if self._dispatching is not None or lineage is None:
            return
        self._generations.retain_lineage(self.context_id, lineage)
        self._generations.remove_orphans(
            self.context_id, tuple(entry.generation for entry in lineage)
        )

    async def _reconcile_code_effects(
        self,
        claim: CodeRunClaim,
        *,
        process_lives: bool,
    ) -> None:
        """Settle what this CodeRun left unsettled and nothing still runs.

        A Handle whose work goes on records its own end, however its code
        ended: the Host's own work always, work the Agent's process runs
        while that process `process_lives`. A call that waits for an approval
        stays open for its answer.
        """

        calls = await self._read(
            lambda rows: rows.where(OPERATION, "claim", str(claim.claim_id))
        )
        for operation in calls:
            if (
                operation.outcome is None
                and not (
                    self._code_work is not None
                    and self._code_work.owns(self.context_id, operation.operation_id)
                )
                and not (
                    process_lives
                    and operation.host_handle_source_operation_id is not None
                )
            ):
                await self._settle_call(operation)

    async def _settle_abandoned_code_calls(self) -> None:
        """End the calls of ended code that stopped with the process.

        Work the Host still runs records its own end, and a call that waits for
        an approval stays open for its answer.
        """

        def abandoned(rows: ContextRows) -> tuple[NativeOperationRecord, ...]:
            return tuple(
                operation
                for operation in open_calls(rows)
                if isinstance(operation.origin, CodeRunOperationOrigin)
                and rows.get(CODE_RUN_CLAIM, str(operation.origin.claim_message_id))
                is None
                # Work with a Handle may still have waited in a queue.
                and (
                    operation.phase is OperationPhase.EXECUTING
                    or operation.returned_handle
                )
                and not is_code_setup_call(operation)
            )

        for operation in await self._read(abandoned):
            if self._code_work is None or not self._code_work.owns(
                self.context_id, operation.operation_id
            ):
                await self._settle_call(operation)

    async def _continue_calls(self, continue_calls: ContinueCodeCalls) -> None:
        """Go on with the approved calls whose code has ended, as answers arrive."""

        subscription = self._contexts.subscribe(self.context_id)
        try:
            while not self._stopping:
                lifecycle, left = await self._read(
                    lambda rows: (rows.context.lifecycle, calls_left_by_code(rows))
                )
                if lifecycle is not ContextLifecycle.OPEN:
                    return
                if left:
                    try:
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

    async def _release_code_work(self) -> None:
        """Stop the Handles code left running, and settle what they leave open."""

        if self._code_work is None:
            return
        await self._release_ended_runs()
        await self._code_work.release_context(self.context_id)
        try:
            for operation in await self._read(self._left_running):
                await self._settle_call(operation)
        except (ContextCommandRefused, ContextRuntimeUnavailableError):
            # The next start of this Context settles what it could not record.
            logger.warning(
                "Released Handles stay unsettled; context_id={}", self.context_id
            )

    @staticmethod
    def _left_running(rows: ContextRows) -> tuple[NativeOperationRecord, ...]:
        context_open = rows.context.lifecycle is ContextLifecycle.OPEN
        return tuple(
            operation
            for operation in open_calls(rows)
            if isinstance(operation.origin, CodeRunOperationOrigin)
            and (
                operation.outlives_its_code
                or (
                    operation.phase is OperationPhase.EXECUTING
                    and outlived_its_code(rows, operation)
                )
            )
            # A setup outlives this Host while its Context stays open; the
            # next start of the Context ends it.
            and not (context_open and is_code_setup_call(operation))
        )

    async def _settle_code_run(
        self,
        settlement: CodeRunSettlement,
        *,
        namespace: AgentDataPlaneNamespaceObservation | None = None,
    ) -> None:
        submission = await self._read(
            lambda rows: rows.get(CODE_RUN, str(settlement.claim.code_run_id))
        )
        if settlement.outcome is CodeRunOutcome.INTERRUPTED:
            if (
                submission is not None
                and submission.origin is CodeRunOrigin.SUBSCRIPTION
            ):
                # The model submitted no such code in its work, so only this
                # says what the firing was to do, and for which event.
                event = await self._event_of(submission)
                code = await self._read(
                    partial(readable_code_of, code_run_id=submission.code_run_id)
                )
                told = "" if event is None else f"{FIRING_EVENT_FOLLOWS}{event}"
                settlement = settlement.model_copy(
                    update={
                        "detail": f"{settlement.detail}{told}{FIRING_CODE_FOLLOWS}{code}"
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

    async def _event_of(self, submission: CodeRunSubmission) -> str | None:
        """The event an action's code was given, from the firing that started it.

        The arguments in the submission are a value graph only the sandbox may
        decode. The occurrence holds the same event.
        """

        found = await self._read(
            lambda rows: rows.readable(
                EVENT_OCCURRENCE,
                RowPage(lookup=("code_run", str(submission.code_run_id)), limit=1),
            )
        )
        if not found:
            return None
        occurrence = found[0][1]
        if isinstance(occurrence, StoredRowInvalid):
            return str(occurrence)
        event = json.dumps(event_task_argument(occurrence.source), ensure_ascii=False)
        return clip_cell(event, _EVENT_CHARS)

    async def _claim_code_run(
        self,
        submission: CodeRunSubmission,
        limit: CodeRunLimit | None,
        now: ContextNow,
    ) -> CodeRunClaim:
        command_id = derive_downstream_command_id(
            MessageId(str(submission.code_run_id)), CLAIM_CODE_RUN
        )
        claim = CodeRunClaim(
            code_run_id=submission.code_run_id,
            context_id=self.context_id,
            claim_id=derive_message_id(command_id, 0),
            goal_revision=submission.goal_revision,
            control_revision=now.record.control_revision,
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

    async def _current_instance_flags(self, now: ContextNow) -> RequestFlags | None:
        """The Instance's flags, None while the Context may not be read."""

        try:
            return instance_flags(await self._configurations.runtime_file_policy(now))
        except (ContextCommandRefused, ContextRuntimeUnavailableError, PermissionError):
            return None

    async def _authority_changed_since(
        self, before: ContextNow, policy: CurrentFilePolicy | None
    ) -> bool:
        """Whether what a start read of its Context's authority is out of date.

        ``policy`` is the File policy it read, None when it read none.
        """

        try:
            now = await self._contexts.now(self.context_id)
            if now.record.declarations != before.record.declarations:
                return True
            return (
                policy is not None
                and await self._configurations.runtime_file_policy(now) != policy
            )
        except (ContextCommandRefused, ContextRuntimeUnavailableError, PermissionError):
            return False

    async def _ended_before_code(self, claim: CodeRunClaim) -> bool:
        """Settle claimed code that must not start any more; whether it was."""

        work = await self._work()
        if not self._stopping and _may_run(claim, work):
            return False
        await self._end_unstarted_code(claim, work)
        return True

    async def _end_unstarted_code(
        self,
        claim: CodeRunClaim,
        work: LaneWork,
        *,
        start_failure: SandboxCrashError | None = None,
    ) -> None:
        """Settle a claim whose code was not sent to its process.

        A Context that moved on, or a person who stopped it, cancelled it. The
        stop of its lanes alone interrupts it, as code that ran is, and the
        Agent decides whether to run it again.
        """

        outcome = CodeRunOutcome.CANCELLED
        by_host = False
        if not _may_run(claim, work):
            detail = "The Context stopped or its goal changed before code execution"
        elif (asked := work.cancelled.get(claim.code_run_id)) is not None:
            detail = asked
        elif ended_by_cancel(work.now.record, claim):
            detail = _OPERATOR_CANCELLED
        elif start_failure is not None:
            outcome = CodeRunOutcome.INTERRUPTED
            detail = _start_failure_detail(start_failure)
        else:
            outcome = CodeRunOutcome.INTERRUPTED
            by_host = provider_stop_marked()
            detail = _HOST_STOPPED_FIRST if by_host else _CONTEXT_STOPPED_FIRST
        await self._settle_code_run(
            CodeRunSettlement(
                claim=claim, outcome=outcome, detail=detail, stopped_by_host=by_host
            )
        )

    async def _name_cancelled_commands(self) -> None:
        """Tell the Agent once which subscriptions a storage upgrade cancelled."""

        if not self._cancelled_unnamed:
            return
        cancelled = await self._read(lambda rows: cancelled_commands_program(rows))
        if cancelled is None:
            self._cancelled_unnamed = False
            return
        subscription_ids, program = cancelled
        command_id = CommandId(
            derive_intent_digest(
                "event.cancelled-commands",
                str(self.context_id),
                *map(str, subscription_ids),
            )
        )
        code_run_id = code_run_id_of(command_id)
        goal, submitted = await self._read(
            lambda rows: (
                goal_revision(rows),
                rows.get(CODE_RUN_RECORD, str(code_run_id)),
            )
        )
        if submitted is not None:
            self._cancelled_unnamed = False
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
                        goal_revision=goal,
                        title="Name the event subscriptions an update cancelled",
                    ),
                ),
            ),
            required_message_id=message_id,
        )

    async def enqueue_event_code(self) -> bool:
        if (await self._contexts.now(self.context_id)).record.paused:
            return False
        await self._name_cancelled_commands()
        goal, firings = await self._read(_GOAL_AND_FIRINGS)
        if not firings:
            return False
        position = await self._read(lambda rows: rows.position)
        head_calls: dict[EventActionId | None, str | None] = {}
        for fire, record in firings:
            subscription = record.subscription
            if isinstance(fire, StoredRowInvalid):
                await self._pause_unreadable(subscription, fire, position)
                return True
            if fire.action not in head_calls:
                action = await self._read(
                    partial(readable_action, action_id=fire.action)
                )
                if isinstance(action, StoredRowInvalid):
                    await self._pause_unreadable(subscription, action, position)
                    return True
                head_calls[fire.action] = (
                    None
                    if action is None
                    else code_head_call(canonical_action_program(action))
                )
            # The firing starts code only while it waits. One that waits again
            # after its code was taken back starts it by another command.
            command_id = CommandId(
                derive_intent_digest("event.code", str(fire.code_run_id), str(position))
            )
            code_run_id = fire.code_run_id
            if fire.action is None:
                raise ValueError(
                    "A firing that waits names no function; "
                    f"message_id={fire.message_id!r}"
                )
            arguments = {"event": event_task_argument(fire.source)}
            notify = subscription.notify
            if record.used_up:
                notify = await self._read(
                    partial(firing_notify, occurrence=fire, record=record)
                )
            now = self._clock()
            message_id = derive_message_id(command_id, 0)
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
                            event_action=fire.action,
                            inputs=CodeRuntimePreparation(
                                args=PythonValueGraph(payload=dump_namespace(arguments))
                            ),
                            goal_revision=goal,
                            notify=notify,
                            title=subscription.name,
                            subscription_id=subscription.subscription_id,
                            claimed_message_id=fire.claimed_message_id,
                        ),
                        head_call=head_calls[fire.action],
                    ),
                ),
                required_message_id=message_id,
            )
        return True

    async def _pause_unreadable(
        self,
        subscription: HeldSubscription,
        damage: StoredRowInvalid,
        position: LogPosition,
    ) -> None:
        """Pause a subscription that needs a damaged row, and tell its Agent.

        The position makes the pause after a resume another one.
        """

        command = await self._read(
            lambda rows: tell_damage(
                rows,
                subscription.subscription_id,
                subscription.name,
                damage,
                at=self._clock(),
                source=_SOURCE,
                episode=str(position),
            )
        )
        await self._submit_retry(command)

    async def _waits_for_a_repair(
        self,
        submission: CodeRunSubmission,
        damage: StoredRowInvalid,
        position: LogPosition,
    ) -> bool:
        """Pause the subscription of code that does not read; whether it did.

        The firing waits again. Nothing is kept for a subscription that ended or
        runs another function.
        """

        subscription_id = submission.subscription_id
        if subscription_id is None:
            return False
        record = await self._read(
            lambda rows: sound_subscription(rows, subscription_id)
        )
        if record is None:
            return False
        try:
            await self._pause_unreadable(record.subscription, damage, position)
        except EventFiringDispatchRefused:
            return False
        return True

    async def _run_code_queue(self, factory: CodeRunRuntimeFactory) -> None:
        """Claim every submitted CodeRun and run it beside the others.

        One resident process runs all of this Context's CodeRuns. It opens
        with the first CodeRun, closes when the Context's execution authority
        narrows, also while it runs nothing, or a CodeRun leaves it unusable,
        and is reclaimed after it has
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
        self._resident = None
        resident_security = RequestFlags()
        rest_seconds = self._residency.code_idle_reclaim_seconds
        # What the Context opened, its process and its sessions, ends once the
        # Context committed nothing for that long. Sessions outlive a process
        # that ended before, so this counts with and without one.
        quiet_at: LogPosition | None = None
        rests_until = math.inf
        # What the process held when its Context came to rest after its last code.
        resting_bytes: int | None = None
        # The claim whose code is not yet running, for a stop to settle.
        opening: CodeRunClaim | None = None
        try:
            async with AsyncExitStack() as residency, anyio.create_task_group() as runs:
                try:
                    while not self._stopping:
                        opening = None
                        if provider_stop_marked():
                            # The next Host starts what is not claimed yet.
                            await subscription.receive()
                            continue
                        work = await self._work()
                        now = work.now
                        if now.record.lifecycle is not ContextLifecycle.OPEN:
                            if now.record.lifecycle is ContextLifecycle.CLOSING:
                                await self._cancel_closing_code(work)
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
                        unclaimed = work.unclaimed
                        if not unclaimed:
                            try:
                                dispatched = await self.enqueue_event_code()
                            except ContextCommandRefused as error:
                                later = await self._work()
                                if (
                                    later.now.record.lifecycle
                                    is not ContextLifecycle.OPEN
                                ):
                                    continue
                                if later.goal_revision != work.goal_revision or (
                                    isinstance(error, EventFiringDispatchRefused)
                                    and later.now.position != now.position
                                ):
                                    continue
                                raise
                            if dispatched:
                                continue
                            if self._code_running:
                                await subscription.receive()
                                continue
                            if execute is not None:
                                await execute.reconcile_sessions()
                            if now.position != quiet_at:
                                quiet_at = now.position
                                rests_until = anyio.current_time() + rest_seconds
                            # A call that goes on, at work or up to a person,
                            # needs no process, but may need its session.
                            left = await self._read(open_calls)
                            reclaim = anyio.Event()
                            if execute is not None:
                                if resting_bytes is None and work.inference is None:
                                    resting_bytes = await execute.memory_bytes()
                                reclaim = self._code_capacity.idle(
                                    self.context_id, resting_bytes
                                )
                            kept = True
                            try:
                                with anyio.CancelScope(
                                    deadline=math.inf if left else rests_until
                                ) as rest:
                                    if execute is None:
                                        await subscription.receive()
                                    else:
                                        kept = await self._idle_while_kept(
                                            subscription, reclaim
                                        )
                            finally:
                                self._code_capacity.busy(self.context_id)
                            if not kept:
                                # The process may hold what a person took
                                # back; the next code opens a fresh one.
                                await residency.aclose()
                                execute = None
                                await self._settle_abandoned_code_calls()
                                continue
                            if not (rest.cancelled_caught or reclaim.is_set()):
                                continue
                            if rest.cancelled_caught:
                                if await self._read(open_calls):
                                    continue
                                rests_until = math.inf
                                if self._code_work is not None:
                                    await self._code_work.close_sessions(
                                        self.context_id
                                    )
                            await residency.aclose()
                            execute = None
                            continue
                        submission = unclaimed[0]
                        # From here on the code runs as it was read now.
                        code = await self._read(
                            partial(
                                readable_code_of, code_run_id=submission.code_run_id
                            )
                        )
                        if isinstance(code, StoredRowInvalid) and (
                            await self._waits_for_a_repair(
                                submission, code, now.position
                            )
                        ):
                            continue
                        security, _reason = await self._read(
                            partial(submitted_flags, code_run_id=submission.code_run_id)
                        )
                        limit: CodeRunLimit | None = None
                        if self._code_running:
                            ended = self._code_ended
                            instance = await self._current_instance_flags(now)
                            if instance is not None:
                                limit = await self._read(
                                    partial(
                                        limit_beside_running_code,
                                        flags=security,
                                        instance=instance,
                                    )
                                )
                            if limit is not None:
                                security = limit.flags
                            elif instance is None or narrower_sandbox(
                                resident_security, security, instance=instance
                            ):
                                # The process is about to end: its last code
                                # settled, or the Context lost its authority.
                                await _receive_unless(subscription, ended)
                                continue
                        try:
                            async with self._code_value_lock:
                                # A stop between the claim and its note here
                                # would leave code that never ran as running.
                                with anyio.CancelScope(shield=True):
                                    claim = await self._claim_code_run(
                                        submission, limit, now
                                    )
                                    opening = claim
                        except ContextCommandRefused:
                            later = await self._contexts.now(self.context_id)
                            if later.record.lifecycle is not ContextLifecycle.OPEN:
                                continue
                            raise
                        if await self._ended_before_code(opening):
                            continue
                        if isinstance(code, StoredRowInvalid):
                            await self._settle_code_run(
                                ended_without_result(
                                    claim,
                                    CodeRunOutcome.CANCELLED,
                                    work.cancelled.get(claim.code_run_id)
                                    or "This code did not run, because it is stored "
                                    f"damaged: {code.kind} {code.key}",
                                    exception_type=None,
                                    stopped_at=None,
                                )
                            )
                            continue
                        submission = submission.model_copy(
                            update={"canonical_code": code, "event_action": None}
                        )
                        opened: ExecuteCodeRun | None = None
                        while opened is None:
                            current: CurrentFilePolicy | None = None
                            try:
                                now = await self._contexts.now(self.context_id)
                                current = (
                                    await self._configurations.runtime_file_policy(now)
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
                                    not await self._resident_kept_by(current)
                                    or (
                                        not self._code_running
                                        and (
                                            self._code_residency_broken
                                            or file_policy.lineage.sandbox
                                            is not process_policy.lineage.sandbox
                                            or not await execute.is_current(now)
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
                                    await self._settle_abandoned_code_calls()
                                if execute is None:
                                    resident_security = security
                                    process_policy = file_policy
                                self._resident = _HeldAuthority(
                                    process_policy, resident_security, now.position
                                )
                                if await self._ended_before_code(opening):
                                    break
                                if execute is None:
                                    await residency.enter_async_context(
                                        self._code_capacity.hold(self.context_id)
                                    )
                                    execute = await residency.enter_async_context(
                                        factory(submission, file_policy=file_policy)
                                    )
                                    execute.bind_code_handlers(
                                        self._call_place, self._tell_task_failure
                                    )
                                    self._code_residency_broken = False
                                resting_bytes = None
                                await self._take_place()
                                if await self._ended_before_code(opening):
                                    break
                                # Code beside it may have begun to wait since.
                                await self._take_place()
                                opened = execute
                            except Exception as error:
                                if provider_stop_marked() and isinstance(
                                    error, SandboxCrashError
                                ):
                                    # A child already reported its own exit. Give
                                    # that outcome priority over a concurrent stop.
                                    with anyio.CancelScope(shield=True):
                                        await self._end_unstarted_code(
                                            opening,
                                            await self._work(),
                                            start_failure=error,
                                        )
                                    break
                                changed = await self._authority_changed_since(
                                    now, current
                                )
                                if not (changed and execute is not None):
                                    await residency.aclose()
                                    execute = None
                                if await self._ended_before_code(opening):
                                    break
                                if provider_stop_marked():
                                    # The stop took what the start needed.
                                    await self._end_unstarted_code(
                                        opening, await self._work()
                                    )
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
                                    ended_without_result(
                                        claim,
                                        CodeRunOutcome.INTERRUPTED,
                                        _start_failure_detail(error),
                                        exception_type=None,
                                        stopped_at=None,
                                    )
                                )
                                break
                        if opened is None:
                            continue
                        active = _RunningCode(
                            claim=claim,
                            submission=submission,
                            authority=_HeldAuthority(
                                file_policy, security, now.position
                            ),
                            execute=opened,
                        )
                        self._held_runs.add(code_run_submitter(submission))
                        self._code_running[claim.claim_id] = active
                        opening = None
                        runs.start_soon(self._run_code, active)
                finally:
                    # On Host stop the lanes own the deadline for the last results.
                    if self._code_running and not (
                        self._stopping and provider_stop_marked()
                    ):
                        runs.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    if opening is not None:
                        await self._end_left_opening(opening)
                    await self._release_code_work()
                finally:
                    await subscription.aclose()

    async def _end_left_opening(self, claim: CodeRunClaim) -> None:
        """Settle the claim a stop cut while its process still opened."""

        try:
            if await self._read(
                lambda rows: open_code_run(rows, claim.code_run_id) is not None
            ):
                await self._end_unstarted_code(claim, await self._work())
        except (ContextCommandRefused, ContextRuntimeUnavailableError):
            # The next start of this Context settles what it could not record.
            logger.warning(
                "Code left opening stays unsettled; claim={}", claim.claim_id
            )

    async def _cancel_closing_code(self, work: LaneWork) -> None:
        """Settle submitted code without starting any more execution."""

        for active in tuple(self._code_running.values()):
            active.cancel(_CODE_CONTEXT_CLOSING)
        for submission in work.unclaimed:
            asked = work.cancelled.get(submission.code_run_id)
            reason = asked or _CODE_CONTEXT_CLOSING
            if asked is None:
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
            claim = await self._claim_code_run(submission, None, work.now)
            await self._settle_code_run(
                ended_without_result(
                    claim,
                    CodeRunOutcome.CANCELLED,
                    reason,
                    exception_type=None,
                    stopped_at=None,
                )
            )
        await self._running_code_left()

    async def _running_code_left(self) -> None:
        """Wait until no CodeRun is listed.

        A CodeRun leaves after its settlement committed, so the log need not
        advance again when it does.
        """

        while self._code_running:
            await self._code_ended.wait()

    async def _take_place(self) -> None:
        """Wait until the resident process has a place to work in."""

        async with self._place_asked:
            await self._code_capacity.run(self.context_id)

    def _leave_place_unless_working(self) -> None:
        """Give the place back once every running CodeRun waits for others."""

        running = self._code_running.values()
        if running and all(active.waiting for active in running):
            self._code_capacity.leave(self.context_id)

    @asynccontextmanager
    async def _call_place(
        self, claim_id: MessageId, code_end: anyio.Event | None
    ) -> AsyncIterator[None]:
        """Do without a place while a call waits; have one before its answer.

        Code that has ended or is being cancelled is not kept waiting for one.
        """

        active = self._code_running.get(claim_id)
        if active is None:
            yield
            return
        call = object()
        handled = False

        def waits() -> None:
            # What this call started can outlive it and wait on.
            if not handled:
                active.waiting.add(call)
                self._leave_place_unless_working()

        try:
            with bind_wait_for_others(waits):
                yield
            if active.waiting == {call}:
                stops = (active.cancel_requested, code_end)
                async with _unless(*(stop for stop in stops if stop is not None)):
                    await self._take_place()
                    active.waiting.discard(call)
        finally:
            handled = True
            active.waiting.discard(call)
            self._leave_place_unless_working()

    async def _run_code(self, active: _RunningCode) -> None:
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
            if settlement.outcome is CodeRunOutcome.FAILED:
                # The refusal of its next call can end code before the lane
                # reads what refused it.
                with anyio.CancelScope(shield=True):
                    await self._observe_code_cancellation()
            if (
                settlement.outcome in {CodeRunOutcome.CANCELLED, CodeRunOutcome.FAILED}
                or interrupted
            ) and active.cancellation_detail is not None:
                # A cancelling CodeRun settles cancelled, even when its code
                # raised another error or its process died on the way.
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
                watchers.start_soon(self._remind_code_progress, active)
                watchers.start_soon(self._remind_task_failures, active)
                watchers.start_soon(self._tell_blocked_loop, active)
                with active.scope:
                    await self._observe_code_cancellation()
                    try:
                        await active.execute(active.submission, claim, settle)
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
            self._leave_place_unless_working()
            self._code_ended.set()
            self._code_ended = anyio.Event()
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
                            ended_without_result(
                                claim,
                                (
                                    CodeRunOutcome.CANCELLED
                                    if cancelled
                                    else CodeRunOutcome.INTERRUPTED
                                ),
                                active.cancellation_detail or stopped_detail,
                                exception_type=None if cancelled else death,
                                stopped_at=stopped_at,
                            )
                        )
                    except ContextCommandRefused:
                        logger.warning(
                            "Code settlement refused for claim: {}", claim.claim_id
                        )
            self._wake()

    async def _remind_code_progress(self, active: _RunningCode) -> None:
        """Remind the model a CodeRun still runs, each time after twice the wait."""

        wait = active.submission.progress_reminder_seconds
        if wait is None:
            return
        while True:
            await anyio.sleep(wait)
            wait *= 2
            try:
                stopped_at = active.execute.stop_points().get(
                    str(active.claim.claim_id)
                )
            except Exception:
                stopped_at = None
            if not await self._remind_code(active, stopped_at):
                return

    async def _tell_blocked_loop(self, active: _RunningCode) -> None:
        """Tell the model, once per episode, that this CodeRun blocks the loop."""

        told = False
        while True:
            await anyio.sleep(_CODE_LOOP_POLL_SECONDS)
            try:
                block = active.execute.loop_block()
            except Exception:
                block = None
            if block is None or block.token != str(active.claim.claim_id):
                told = False
                continue
            if told or active.cancel_requested.is_set():
                continue
            told = True
            if not await self._remind_code(
                active, block.stopped_at, blocked_loop_seconds=block.blocked_seconds
            ):
                return

    async def _tell_task_failure(
        self, claim_id: MessageId, failure: CodeRunTaskFailure
    ) -> None:
        active = self._code_running.get(claim_id)
        if active is None or active.cancel_requested.is_set():
            return
        if active.submission.effective_notify is CodeRunNotify.NEVER:
            return
        if active.pending_failure is None:
            active.pending_failure = failure
            active.failure_ready.set()
        else:
            active.pending_failure = active.pending_failure.followed_by(failure)

    async def _remind_task_failures(self, active: _RunningCode) -> None:
        """Report a first batch immediately, then double each busy interval."""

        while True:
            await active.failure_ready.wait()
            quiet = _FAILURE_QUIET_SECONDS
            while active.pending_failure is not None:
                failure, active.pending_failure = active.pending_failure, None
                active.failure_ready = anyio.Event()
                if active.cancel_requested.is_set():
                    return
                due = anyio.current_time() + quiet
                if not await self._remind_code(
                    active, failure.stopped_at, failure=failure
                ):
                    return
                await anyio.sleep_until(due)
                quiet *= 2

    async def _remind_code(
        self,
        active: _RunningCode,
        stopped_at: CodeRunStopPoint | None,
        *,
        blocked_loop_seconds: float | None = None,
        failure: CodeRunTaskFailure | None = None,
    ) -> bool:
        claim = active.claim
        submission = active.submission
        active.reminder_ordinal += 1
        reminder = CodeRunStillRunning(
            code_run_id=submission.code_run_id,
            context_id=self.context_id,
            claim_id=claim.claim_id,
            ordinal=active.reminder_ordinal,
            elapsed_seconds=anyio.current_time() - active.started,
            title=submission.title,
            stopped_at=stopped_at,
            blocked_loop_seconds=blocked_loop_seconds,
            task_failure=None if failure is None else failure.detail,
            failure_count=1 if failure is None else failure.count,
            other_failure_lines=() if failure is None else failure.other_lines,
        )
        if not reminder.applies_to(submission):
            return False
        command_id = CommandId(
            derive_intent_digest(
                str(REMIND_CODE_RUN), str(claim.claim_id), str(reminder.ordinal)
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
                        reminder=reminder,
                    ),
                ),
                required_message_id=message_id,
            )
        except ContextCommandRefused:
            return False
        return True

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
                    ended_without_result(
                        active.claim,
                        CodeRunOutcome.CANCELLED,
                        active.cancellation_detail or "",
                        exception_type=None,
                        stopped_at=None,
                    )
                )
                return
        except Exception:
            logger.exception("Code cancellation failed: {}", active.claim.claim_id)
        await anyio.sleep(self._execution.compute_stop_grace_seconds)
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
            work = await self._work()
            if work.now.record.lifecycle is not ContextLifecycle.OPEN:
                for active in running:
                    active.cancel(_CODE_CONTEXT_CLOSING)
                return
            read = await self._current_authority(
                *(active.authority for active in running), self._resident
            )
            # A goal revision changes the authority too; the revision may land
            # while the policy is read, and then it is the reason.
            work = await self._work()
        except ContextRuntimeUnavailableError:
            for active in running:
                active.cancel("The Context execution authority became unavailable")
            return
        for active in running:
            claim = active.claim
            asked = work.cancelled.get(claim.code_run_id)
            if claim.goal_revision != work.goal_revision:
                active.cancel(CODE_RUN_GOAL_CHANGED)
            elif read is None or not active.authority.kept_by(
                read.policy, read.taken_back
            ):
                active.cancel(
                    "The Context execution authority changed during this CodeRun"
                )
            elif asked is not None:
                active.cancel(asked)
            elif ended_by_cancel(work.now.record, claim):
                active.cancel(_OPERATOR_CANCELLED)
            else:
                active.authority.widen(read.policy, read.position)
        # The process may hold what any of its code was allowed, and a wider
        # process keeps what narrower code of it was allowed. What it lost
        # stays held here until the process closes.
        resident = self._resident
        if (
            read is not None
            and resident is not None
            and resident.kept_by(read.policy, read.taken_back)
        ):
            resident.widen(read.policy, read.position)

    async def _current_authority(
        self, *held: _HeldAuthority | None
    ) -> _AuthorityRead | None:
        """The current policy, and what was taken back since any of `held`.

        A revocation that follows its grant at once leaves no trace in the
        policy, so the facts say it. None when the Context has no authority.
        """

        try:
            now, policy = await self._configurations.runtime_file_authority(
                self.context_id
            )
            after = min(
                (item.position for item in held if item is not None),
                default=now.position,
            )
            taken_back: list[_TakenBack] = []
            while page := await self._contexts.read_by_name(
                self.context_id,
                CONTEXT_WORKSPACE_GRANT_REVOKED,
                after=after,
                limit=_REVOCATION_PAGE,
            ):
                for position, _, message in page:
                    fact = message.data
                    if isinstance(fact, ContextWorkspaceGrantRevoked) and fact.removed:
                        taken_back.append(_TakenBack(position, fact.entry))
                    after = position
        except (ContextCommandRefused, PermissionError):
            return None
        return _AuthorityRead(policy, now.position, tuple(taken_back))

    async def _resident_authority(self) -> _AuthorityRead | None:
        """As above for the process, which keeps nothing while it is unreadable."""

        try:
            return await self._current_authority(self._resident)
        except ContextRuntimeUnavailableError:
            return None

    async def _resident_kept_by(self, current: CurrentFilePolicy) -> bool:
        """Whether the process holds nothing that `current` refuses."""

        async with self._code_observation_lock:
            resident = self._resident
            read = await self._resident_authority()
            return (
                read is not None
                and resident is not None
                and resident.kept_by(current, read.taken_back)
            )

    async def _idle_while_kept(
        self, subscription: ContextLogAdvanceSubscription, reclaim: anyio.Event
    ) -> bool:
        """Wait for work while the idle process may keep what it has open.

        False as soon as it may not: a grant was taken back or a setting
        narrowed, and what ended code left open there must end now.
        """

        while True:
            changed = self._authority_changed = anyio.Event()
            async with self._code_observation_lock:
                resident = self._resident
                read = await self._resident_authority()
                if (
                    read is None
                    or resident is None
                    or not resident.kept_by(read.policy, read.taken_back)
                ):
                    return False
                resident.widen(read.policy, read.position)
            if await _receive_unless(subscription, reclaim, changed):
                return True
            if reclaim.is_set():
                return True

    async def observe_inherited_authority(
        self, changed: frozenset[ContextId] | None
    ) -> None:
        """Judge what runs or idles here after an ancestor or the Instance changed.

        `changed` names the Contexts that changed, None when any may have.
        """

        resident = self._resident
        if resident is not None and (
            changed is None
            or not changed.isdisjoint(
                node.context_id for node in resident.policy.lineage.nodes[:-1]
            )
        ):
            self._authority_changed.set()
            await self._observe_code_cancellation()
        await self._end_refused_connections()

    async def _end_refused_connections(self) -> None:
        """Close the open connections whose destination is no longer allowed.

        A request or a download goes on after its code and its process, so
        their end does not close it.
        """

        if self._connections is not None:
            await self._connections.authority_changed(self.context_id)

    async def _watch(self, subscription: ContextLogAdvanceSubscription) -> None:
        while True:
            await subscription.receive()
            await self._observe_code_cancellation()
            await self._end_refused_connections()
            self._wake()

    async def _recover(self) -> None:
        """Settle everything the last lifetime of these lanes left running."""

        if self._released_results is not None:
            await self._released_results(self.context_id)
        work = await self._work()
        running = work.running
        if running:
            claimed = {claim.code_run_id for claim in running}
            self._held_runs.update(
                code_run_submitter(code)
                for code in work.submitted
                if code.code_run_id in claimed
            )
            positions = read_code_run_positions(
                context_runtime_artifacts_root(self._instance_root, self.context_id)
            )
            for claim in running:
                await self._reconcile_code_effects(claim, process_lives=False)
                await self._settle_code_run(
                    ended_without_result(
                        claim,
                        CodeRunOutcome.INTERRUPTED,
                        _HOST_STOPPED,
                        exception_type=None,
                        stopped_at=positions.get(str(claim.claim_id)),
                    )
                )
        await self._settle_abandoned_code_calls()
        await self._end_interrupted_maintenance()

    def _begin_work(self, group: TaskGroup) -> None:
        """Start what may run once the last lifetime of these lanes is settled."""

        if self._code_runtime_factory is not None:
            group.start_soon(self._run_code_queue, self._code_runtime_factory)
        if self._continue_code_calls is not None:
            group.start_soon(self._continue_calls, self._continue_code_calls)
        if self._admission is not None:
            self._admission.release_admission(self.context_id)
            # What was held back commits nothing more, so nothing else
            # dispatches it.
            group.start_soon(
                self._admission.dispatch_pending_context_conversation, self.context_id
            )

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
            recovered = await self._waiting_for_damaged_rows(self._recover)
            async with anyio.create_task_group() as group:
                self._group = group
                group.start_soon(self._watch, subscription)
                if recovered:
                    self._begin_work(group)
                task_status.started()
                while True:
                    with anyio.CancelScope() as reconcile:
                        self._reconcile_scope = reconcile
                        if self._abandon_reconcile:
                            reconcile.cancel()
                        if not recovered and not self._stopping:
                            recovered = await self._waiting_for_damaged_rows(
                                self._recover
                            )
                            if recovered:
                                self._begin_work(group)
                        if recovered:
                            await self._waiting_for_damaged_rows(self._reconcile)
                    self._reconcile_scope = None
                    if self._stopping and self._dispatching is None:
                        if provider_stop_marked() and not self._abandon_reconcile:
                            with anyio.move_on_after(
                                self._execution.compute_stop_grace_seconds
                            ):
                                await self._running_code_left()
                        break
                    await self._wake_receive.receive()
                group.cancel_scope.cancel()
        finally:
            self._group = None
            if self._admission is not None:
                self._admission.release_admission(self.context_id)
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
        released_results: ReleasedResults | None = None,
        instance_root: Path,
        clock: Callable[[], OccurredAt],
        execution_config: ExecutionConfig,
        residency_config: ResidencyConfig,
        diagnostics: RuntimeDiagnosticSink | None = None,
        restart_policy: ObserverRestartPolicy = OBSERVER_RESTART_POLICY,
        operation_recovery: InterruptedOperationRecovery = settle_interrupted_operation,
        code_runtime_factory: CodeRunRuntimeFactory | None = None,
        code_work: CodeRunHandleWork | None = None,
        connections: OpenConnections | None = None,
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
        self._released_results = released_results
        self._instance_root = instance_root
        self._clock = clock
        self._execution = execution_config
        self._operation_recovery = operation_recovery
        self._code_runtime_factory = code_runtime_factory
        self._code_work = code_work
        self._connections = connections
        self._continue_code_calls = continue_code_calls
        self._execute_inference = execute_inference
        self._residency = residency_config
        self._code_capacity = CodeResidencyPool(
            residency_config.max_resident_tasks,
            residency_config.resting_code_max_bytes,
        )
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
        """Run the Context's lanes, unless they failed past the restart bound.

        A closing Context starts no new work, and its close needs what is still
        open ended. An earlier failure does not keep that from being tried.
        """

        group = self._group
        if group is None:
            raise RuntimeError("Context scheduler lifetime is not open")
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            await self._require_startable(context_id)
            existing = self._lanes.get(context_id)
            if existing is not None and not existing._stopping:
                return
            if existing is not None:
                await existing.stop()
                await self._require_startable(context_id)
                if self._lanes.get(context_id) is existing:
                    self._lanes.pop(context_id)
            lanes = self._new_lanes(context_id)
            try:
                await group.start(self._serve, lanes)
            except BaseException:
                self._lanes.pop(context_id, None)
                raise

    async def _require_startable(self, context_id: ContextId) -> None:
        fault = self._faults.get(context_id)
        if fault is None:
            return
        now = await self._contexts.now(context_id)
        if now.record.lifecycle is not ContextLifecycle.CLOSING:
            raise RuntimeError(
                f"Context execution is unavailable: {context_id}"
            ) from fault
        del self._faults[context_id]

    def _new_lanes(self, context_id: ContextId) -> ContextLanes:
        lanes = ContextLanes(
            context_id=context_id,
            contexts=self._contexts,
            configurations=self._configurations,
            released_results=self._released_results,
            instance_root=self._instance_root,
            clock=self._clock,
            execution_config=self._execution,
            residency_config=self._residency,
            code_capacity=self._code_capacity,
            code_runtime_factory=self._code_runtime_factory,
            code_work=self._code_work,
            connections=self._connections,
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
        and is replaced after the restart policy's doubling delay, or as often
        as it takes when the Host lacked a machine resource;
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
        lacked: ContextOwnerFailure | None = None
        try:
            while True:
                began_at = anyio.current_time()
                try:
                    await lanes.run(task_status=started)
                    break
                except Exception as error:
                    lacks = failure_to_try_again(error)
                    if lacks is not None and not started.fired:
                        # Whoever starts it asks again.
                        raise
                    if anyio.current_time() - began_at >= policy.stable_seconds:
                        failures = 0
                    if lacks is None:
                        failures += 1
                        delay = policy.first_delay_seconds * 2 ** (failures - 1)
                    else:
                        # Nothing is wrong with this Context, so the failure
                        # does not count towards the bound.
                        delay = TRY_AGAIN_SECONDS
                    restart = (
                        started.fired
                        and not lanes._stopping
                        and failures <= policy.attempts
                    )
                    if lacks is None or lacks is not lacked:
                        logger.exception(
                            "Context execution stopped: context_id={}", context_id
                        )
                        self._publish_execution_failure(
                            context_id, error, delay=delay if restart else None
                        )
                    lacked = lacks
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

    def holds_process(self, context_id: ContextId) -> bool:
        """Whether the Context's code still has a process, with what it keeps."""

        return self._code_capacity.holds(context_id)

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
                scoped = changes.contexts and not changes.unscoped
                for lanes in tuple(self._lanes.values()):
                    await lanes.observe_inherited_authority(
                        frozenset(changes.contexts) if scoped else None
                    )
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
