"""One real Step executor over recorded decisions and the sandbox port."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Protocol

from anyio import current_time
from loguru import logger
from opentelemetry.trace import StatusCode
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import expected_failure_sentence
from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.execution.sandbox import OnSyscallCallback
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import SyscallError
from perdura.abi.notice.agent_context import (
    AgentDataPlaneLostValueGraph,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneNamespaceRecovery,
    AgentHandleRecoveryOutcome,
    AgentNamespaceUnrestoredReason,
)
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelReasoningContinuity,
    ProviderErrorCode,
)
from perdura.abi.plugin.provider_stream_liveness import provider_stop_marked
from perdura.abi.plugin.resource_driver import HeldResource
from perdura.app.recorded_step_decision import RecordedStepInputFailed
from perdura.infra.runtime.execution.eager_mcp_activation import (
    EagerMcpConfigShapeError,
    EagerMcpKernelPort,
    activate_eager_mcp_servers,
    bound_mcp_handles,
)
from perdura.infra.runtime.execution.step_decision_provider import (
    ITEM_CEILING_TEXT_KEY,
    OUTPUT_LIMIT_CODE_KEY,
    is_item_ceiling_stop,
    is_missing_native_tool_call,
    is_output_limit_stop,
    recorded_model_request_failure,
)
from perdura.infra.telemetry.otel import get_tracer
from perdura.kernel.context.permissions import GoalApprovalGrants, bind_allow_once_goal
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.code_history_compression import (
    COMPRESSION_CODE_ERROR_LOCATION,
    COMPRESSION_RESULT_ERROR_LOCATION,
    canonicalize_code_history_compression_code,
    code_history_compression_text,
)
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.handle_authorities import ContextStateReader
from perdura.kernel.execution.handle_recovery import (
    DurableControlAuthority,
    ResourceAuthorityIndex,
    plan_handle_recovery,
)
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.handle_state_refresh import (
    DriverTableStateSource,
    DurableControlStateSource,
    FirstAnswerHandleStateSource,
    HandleStateSource,
    OperationRecordStateSource,
    refresh_handle_observations,
)
from perdura.kernel.execution.lost_process import (
    LostProcessFacts,
    interrupted_step_calls,
    lost_process_statement,
    lost_step_operations,
    restored_step_index,
    unsaved_interrupted_step,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepCompletedExit,
    StepError,
    StepErroredExit,
    StepExecutionRecord,
    StepExitKind,
    StepFailedExit,
    StepOutput,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    NamespaceGenerationAvailability,
    NamespaceHandleBinding,
    NamespacePayloadChecksum,
    NamespaceRestorePayload,
    dump_namespace,
)
from perdura.kernel.execution.namespace_state import (
    StepRuntimeMailboxHandleBinding,
    StepRuntimePreparation,
)
from perdura.kernel.execution.namespace_transport import decode_generation
from perdura.kernel.execution.opening_bound_mcp import with_bound_mcp_handles
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueUnavailable,
)
from perdura.kernel.execution.runtime_context import (
    RecordedStepRuntimeContext,
    StepRuntimeContext,
)
from perdura.kernel.execution.sandbox_errors import (
    EXEC_DEADLINE_STEP_ERROR_LOCATION,
    EXEC_DEADLINE_STEP_ERROR_SUMMARY,
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
    SANDBOX_DEATH_STEP_ERROR_SUMMARY,
    SandboxComputeCeilingExceeded,
    SandboxCrashError,
    SandboxExecDeadlineExceeded,
    exec_deadline_statement,
    exec_deadline_stop_statement,
    is_exec_deadline_stop_error,
    sandbox_death_statement,
)
from perdura.kernel.execution.step_cancellation import cancelled_step_report
from perdura.kernel.execution.step_decision import (
    COMPLETION_PARSE_ERROR_LOCATION,
    AgentCompletionParsePolicy,
    ParsedAgentCompletion,
    parse_agent_completion,
)
from perdura.kernel.execution.step_interruption import StepInterruptedByHostStop
from perdura.kernel.execution.step_sentences import StepSentence, step_sentence
from perdura.kernel.execution.unreferenced_resources import unreferenced_resources
from perdura.kernel.execution.usage import run_inference_totals
from perdura.kernel.operation.deadline import OperationDeadline, create_local_deadline
from perdura.kernel.run.commands import RunContinue, RunFail
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL

# The summary must stay identical across occurrences: it is part of the
# observation the no-progress limit compares.
_OUTPUT_LIMIT_SUMMARY = (
    "Model reply stopped at the output limit; no code ran for this Step"
)
_OUTPUT_LIMIT_AGENT_SENTENCE = step_sentence(StepSentence.OUTPUT_LIMIT)
_OUTPUT_LIMIT_CODE_SENTENCE = step_sentence(StepSentence.OUTPUT_LIMIT_CODE)
_ITEM_CEILING_SUMMARY = (
    "Model reply stopped at the output-item ceiling; no code ran for this Step"
)
_ITEM_CEILING_AGENT_SENTENCE = step_sentence(StepSentence.ITEM_CEILING)
_MISSING_NATIVE_TOOL_CALL_SUMMARY = (
    "Model completion carried no execute_python call; no code ran for this Step"
)
PYTHON_VALUE_PREPARE_ERROR_LOCATION = "LiveAgentStepExecution.run.prepare.python_value"


def _decision_text(error: SyscallError, key: str) -> str:
    details = error.details
    if not isinstance(details, dict):
        return ""
    raw = details.get(key)
    return raw if isinstance(raw, str) else ""


def _expected_decision_continuation(
    *,
    summary: str,
    agent_sentence: str,
    unexecuted_output: str,
) -> StepExecutionReport:
    """One expected decision failure that continues the Task and runs no code."""

    return StepExecutionReport(
        exit=StepFailedExit(
            kind=StepExitKind.FAILED,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=agent_sentence,
                location="LiveAgentStepExecution.run.decision",
                expected=True,
            ),
        ),
        transition=RunContinue(),
        unexecuted_output=unexecuted_output,
    )


def _streaming_by_default(_execution: CommittedStepExecution) -> bool:
    return True


class StepInputResolver(Protocol):
    async def prepare(self, execution: CommittedStepExecution) -> None: ...

    """Return only a completion/source input whose Syscall fact is committed."""

    async def resolve(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: OperationDeadline | None,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion: ...

    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None: ...


class StepRuntimePreparationResolver(Protocol):
    """Resolve one complete typed me payload at the composition boundary."""

    def resolve(self, execution: CommittedStepExecution) -> StepRuntimePreparation: ...


class SandboxStepPort(Protocol):
    async def start(self) -> None: ...

    async def execute(
        self,
        *,
        step_id: StepId,
        step_index: StepSeq,
        canonical_code: str,
        runtime_context: StepRuntimeContext,
        first_operation_ordinal: int,
        syscall_handler: OnSyscallCallback,
        deadline: OperationDeadline,
    ) -> StepExecutionReport: ...

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes: ...

    async def restore_namespace(self, payload: bytes) -> None: ...

    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation: ...

    async def apply_handle_states(
        self,
        assignments: tuple[HandleStateAssignment, ...],
    ) -> None: ...

    async def close(self) -> None: ...


class MailboxHandleBindingConsumer(Protocol):
    def __call__(
        self, step_id: StepId, bindings: tuple[StepRuntimeMailboxHandleBinding, ...]
    ) -> None: ...


class PreEffectAuthorizationContinuation(Protocol):
    """Finish granted pre-effect operations before this Step's own Python runs."""

    async def continue_pre_effect_authorizations(
        self, *, current_step_id: StepId
    ) -> None: ...


class LiveAgentStepExecution:
    """Render, resolve one recorded decision, and execute its canonical code."""

    def __init__(
        self,
        *,
        run: RunRecord,
        handle_classes: HandleClassRegistry,
        input_resolver: StepInputResolver,
        sandbox: SandboxStepPort,
        syscall_handler: OnSyscallCallback,
        step_runtime_preparation: StepRuntimePreparationResolver,
        goal_grants: GoalApprovalGrants,
        context_state: ContextStateReader,
        handle_authorities: Mapping[str, DurableControlAuthority],
        resource_authority_index: ResourceAuthorityIndex,
        clock: Callable[[], OccurredAt],
        decision_operation_timeout_seconds: float,
        compute_operation_timeout_seconds: float,
        decision_completion_is_streaming: (
            Callable[[CommittedStepExecution], bool] | None
        ) = None,
        eager_mcp_kernel: EagerMcpKernelPort | None = None,
        mailbox_handle_binding_consumer: MailboxHandleBindingConsumer | None = None,
        continue_pre_effect: PreEffectAuthorizationContinuation | None = None,
    ) -> None:
        self._context_id = run.invocation.context_id
        self._run_id = run.invocation.run_id
        self._context_lineage = tuple(
            item.context_id for item in run.configuration.lineage
        )
        self._handle_classes = handle_classes
        self._goal_grants = goal_grants
        self._context_state = context_state
        self._handle_authorities = handle_authorities
        self._resource_authority_index = resource_authority_index
        self._input_resolver = input_resolver
        self._sandbox = sandbox
        self._syscall_handler = syscall_handler
        self._step_runtime_preparation = step_runtime_preparation
        self._clock = clock
        # Two sequential operations within one Step, each minted its own fresh
        # absolute deadline from its own budget instead of sharing the one
        # dispatch-level deadline: a slow-but-progressing decision (the model
        # completion `_resolve_step_input` resolves) never starves the
        # sandboxed compute phase's budget (`exec_step`/`exec_block`), or is
        # starved by it.
        self._decision_operation_timeout_seconds = decision_operation_timeout_seconds
        self._compute_operation_timeout_seconds = compute_operation_timeout_seconds
        self._decision_completion_is_streaming = (
            decision_completion_is_streaming
            if decision_completion_is_streaming is not None
            else _streaming_by_default
        )
        self._eager_mcp_kernel = eager_mcp_kernel
        self._mailbox_handle_binding_consumer = mailbox_handle_binding_consumer
        self._continue_pre_effect = continue_pre_effect
        self._started = False
        self._closed = False
        self._namespace_recovery: AgentDataPlaneNamespaceRecovery | None = None
        # What the current Step was shown; its changes are measured against it.
        self._shown_namespace: AgentDataPlaneNamespaceObservation | None = None
        # The Handle bindings of the namespace this residency last published
        # or restored: what the Task references. Unknown until one of the two
        # has happened here, and nothing is closed by reference while unknown.
        self._referenced_bindings: tuple[NamespaceHandleBinding, ...] | None = None

    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        cancelled = cancelled_step_report(
            self._context_state.resident_state(self._context_id).run(self._run_id)
        )
        if cancelled is not None:
            return cancelled
        state = self._context_state.resident_state(self._context_id)
        with bind_allow_once_goal(
            self._goal_grants, str(self._context_id), state.record.permission_goal_epoch
        ):
            return await self._run_bound(
                execution, execution_deadline=execution_deadline
            )

    async def _run_bound(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        # The dispatch deadline bounds admission work; decision and compute
        # each mint their own deadline when that phase starts.
        # AOP seam: the Step root span is the trace anchor every runtime span of
        # this Step hangs under (provider completions in this task context,
        # sandbox syscalls through the propagated traceparent). Purely
        # observability - removing it changes neither what runs nor how often.
        with get_tracer().start_as_current_span(
            "step",
            attributes={
                "perdura.context_id": str(self._context_id),
                "perdura.run_id": str(execution.run.invocation.run_id),
                "perdura.step_id": str(execution.step_id),
                "perdura.step_seq": int(execution.step_index),
                "perdura.step_mode": execution.mode.value,
            },
        ) as span:
            with logger.contextualize(
                context_id=str(self._context_id),
                run_id=str(execution.run.invocation.run_id),
                step_id=str(execution.step_id),
            ):
                report = await self._run(
                    execution,
                    execution_deadline=execution_deadline,
                )
                totals = run_inference_totals(
                    self._context_state.resident_state(self._context_id),
                    self._context_id,
                    execution.run.invocation.run_id,
                )
                for cause, count in totals.deviation_counts.items():
                    span.set_attribute(f"perdura.run.deviations.{cause}", count)
                exit_state = report.exit
                if isinstance(exit_state, (StepFailedExit, StepErroredExit)):
                    span.set_status(
                        StatusCode.ERROR,
                        description=exit_state.error.developer.summary,
                    )
                return report

    async def _run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        if self._closed:
            raise RuntimeError("LiveAgentStepExecution.run: runtime is closed")
        self._shown_namespace = None
        startup = await self._start_sandbox(execution)
        if startup is not None:
            return startup
        prepared = await self._prepare_execution(execution, execution_deadline)
        if isinstance(prepared, StepExecutionReport):
            return prepared
        prepared_execution, preparation = prepared
        namespace = await self._prepare_namespace(prepared_execution, preparation)
        if isinstance(namespace, StepExecutionReport):
            return namespace
        decision = await self._resolve_decision(
            prepared_execution,
            namespace,
        )
        if isinstance(decision, StepExecutionReport):
            return decision
        parsed = _parse_execution_code(prepared_execution, decision)
        if isinstance(parsed, StepExecutionReport):
            return parsed
        parsed_completion, canonical_code = parsed
        if execution.mode is StepMode.COMPRESSION:
            output = StepOutput(value=None)
            return StepExecutionReport(
                exit=StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
                transition=RunContinue(),
                execution=StepExecutionRecord(
                    canonical_code=parsed_completion.canonical_code,
                    intent_summary=parsed_completion.summary,
                    reasoning_content=decision.reasoning_content,
                    reasoning_continuity=decision.reasoning_continuity,
                    runtime_context=RecordedStepRuntimeContext.record(
                        preparation.portable_context()
                    ),
                    execution_result=output,
                    code_history_compaction_result=code_history_compression_text(
                        parsed_completion.canonical_code
                    ),
                    text_output=StepTextOutput(),
                    execution_ms=0,
                ),
            )
        return await self._execute_step(
            prepared_execution,
            preparation,
            canonical_code,
            intent_summary=parsed_completion.summary,
            reasoning_content=decision.reasoning_content,
            reasoning_continuity=decision.reasoning_continuity,
        )

    async def _start_sandbox(
        self, execution: CommittedStepExecution
    ) -> StepExecutionReport | None:
        if not self._started:
            if provider_stop_marked():
                raise SandboxCrashError(
                    "sandbox start refused: the host stop is already marked"
                )
            try:
                await self._sandbox.start()
            except SandboxComputeCeilingExceeded:
                raise
            except SandboxCrashError as crash:
                return await self._recover_dead_sandbox(
                    execution, crash, stage="sandbox_start"
                )
            self._started = True
        return None

    async def _prepare_execution(
        self,
        execution: CommittedStepExecution,
        execution_deadline: LocalDeadline,
    ) -> tuple[CommittedStepExecution, StepRuntimePreparation] | StepExecutionReport:
        try:
            preparation = self._step_runtime_preparation.resolve(execution)
            if self._mailbox_handle_binding_consumer is not None:
                self._mailbox_handle_binding_consumer(
                    execution.step_id, preparation.mailbox_handle_bindings
                )
        except (PythonValueUnavailable, PythonValueCorrupt) as error:
            return _python_value_preparation_failure(execution, error)
        if (
            self._eager_mcp_kernel is not None
            and execution.step_index == StepSeq(0)
            and execution.goal_signature.creator is None
        ):
            try:
                mcp_eager = await activate_eager_mcp_servers(
                    self._eager_mcp_kernel,
                    context_id=self._context_id,
                    run_id=execution.run.invocation.run_id,
                    step_id=execution.step_id,
                    deadline=execution_deadline,
                )
            except EagerMcpConfigShapeError as error:
                summary = str(error)
                logger.warning(
                    "LiveAgentStepExecution stage=eager_mcp_activation "
                    "outcome=config_shape_failure run_id={} step_id={} "
                    "reason={}",
                    execution.run.invocation.run_id,
                    execution.step_id,
                    summary,
                )
                return StepExecutionReport(
                    exit=StepFailedExit(
                        kind=StepExitKind.FAILED,
                        error=StepError(
                            category=ErrorCategory.EXECUTION_FAILED,
                            developer=DeveloperDiagnostic(summary=summary),
                            agent_sentence=stated_text_sentence(
                                None,
                                summary,
                                FailureClause.DID_NOT_COMPLETE,
                                subject="This Step",
                            ),
                            location="LiveAgentStepExecution.run.eager_mcp_activation",
                        ),
                    ),
                    transition=RunFail(
                        error=RunFailure(
                            category=ErrorCategory.EXECUTION_FAILED,
                            developer=DeveloperDiagnostic(summary=summary),
                            agent_sentence=stated_text_sentence(
                                None,
                                summary,
                                FailureClause.DID_NOT_COMPLETE,
                                subject="This Agent",
                            ),
                            exit_code=1,
                        ),
                        origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                    ),
                )
            if mcp_eager.bindings or mcp_eager.failed:
                if mcp_eager.bindings:
                    preparation = preparation.model_copy(
                        update={"mcp_eager_handle_bindings": mcp_eager.bindings}
                    )
                context = execution.agent_context
                execution = execution.model_copy(
                    update={
                        "agent_context": context.model_copy(
                            update={
                                "visible_messages": with_bound_mcp_handles(
                                    context.visible_messages,
                                    bound_mcp_handles(mcp_eager.bindings),
                                    mcp_eager.failed,
                                )
                            }
                        )
                    }
                )
        return execution, preparation

    async def _prepare_namespace(
        self,
        execution: CommittedStepExecution,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation | StepExecutionReport:
        preparation_started_at = time.perf_counter()
        logger.debug(
            "LiveAgentStepExecution stage=prepare_step_runtime operation=prepare "
            "run_id={} step_id={} step_index={}",
            execution.run.invocation.run_id,
            execution.step_id,
            execution.step_index,
        )
        # One sandbox process serves both calls below, so one handler names the
        # stage in which it stopped.
        sandbox_stage = "prepare_step_runtime"
        try:
            with get_tracer().start_as_current_span("step.prepare"):
                namespace_observation = await self._sandbox.prepare_step(preparation)
            logger.debug(
                "LiveAgentStepExecution stage=prepare_step_runtime outcome=ok "
                "run_id={} step_id={} step_index={} elapsed_ms={:.1f}",
                execution.run.invocation.run_id,
                execution.step_id,
                execution.step_index,
                (time.perf_counter() - preparation_started_at) * 1000,
            )
            # Every observed Handle is asked of the authority that holds its
            # object, once per Step, after the Step's inbox was reserved: the
            # prompt is rendered from the answers and the sandbox carries them
            # before the Step's code runs. A recorded decision is replayed
            # without rendering, and its code still reads the states, so this
            # runs for it too. Nothing is committed here.
            refresh = await refresh_handle_observations(
                namespace_observation,
                self._handle_state_source(),
                step_started_at=execution.occurred_at,
                holding_run_id=execution.run.invocation.run_id,
            )
            if refresh.assignments:
                sandbox_stage = "apply_handle_states"
                with get_tracer().start_as_current_span("step.apply_handle_states"):
                    await self._sandbox.apply_handle_states(refresh.assignments)
        except SandboxComputeCeilingExceeded:
            raise
        except SandboxCrashError as crash:
            return await self._recover_dead_sandbox(
                execution, crash, stage=sandbox_stage
            )
        namespace_observation = refresh.observation
        self._shown_namespace = namespace_observation
        return namespace_observation

    async def _resolve_decision(
        self,
        execution: CommittedStepExecution,
        namespace_observation: AgentDataPlaneNamespaceObservation,
    ) -> ModelCompletion | StepExecutionReport:
        decision_started_at = time.perf_counter()
        logger.debug(
            "LiveAgentStepExecution stage=decision_provider operation=resolve "
            "run_id={} step_id={} step_index={}",
            execution.run.invocation.run_id,
            execution.step_id,
            execution.step_index,
        )
        try:
            await self._input_resolver.prepare(execution)
            # Provider initialization is preparation, outside the completion's
            # absolute clock. Streaming decisions retain their idle-only bound.
            decision_local_deadline = (
                LocalDeadline.idle_only()
                if self._decision_completion_is_streaming(execution)
                else create_local_deadline(self._decision_operation_timeout_seconds)
            )
            decision_deadline = (
                None
                if decision_local_deadline.is_idle_only
                else OperationDeadline(
                    deadline_at=OccurredAt(
                        float(self._clock())
                        + decision_local_deadline.remaining_seconds(current_time())
                    )
                )
            )
            # The span context marks itself ERROR and records the exception when
            # the resolver fails, so the failure is visible without duplicating
            # the status handling in the except branch below.
            with get_tracer().start_as_current_span("step.decision"):
                step_input = await self._resolve_step_input(
                    execution,
                    namespace_observation,
                    decision_deadline,
                    execution_deadline=decision_local_deadline,
                )
        except RecordedStepInputFailed as failure:
            summary = failure.error.developer.summary
            logger.warning(
                "LiveAgentStepExecution stage=decision_provider outcome=failed "
                "run_id={} step_id={} step_index={} elapsed_ms={:.1f} reason={}",
                execution.run.invocation.run_id,
                execution.step_id,
                execution.step_index,
                (time.perf_counter() - decision_started_at) * 1000,
                summary,
            )
            return _decision_failure_report(failure)
        except StepInterruptedByHostStop:
            logger.info(
                "LiveAgentStepExecution stage=decision_provider "
                "outcome=interrupted_by_host_stop run_id={} step_id={} "
                "step_index={} elapsed_ms={:.1f}",
                execution.run.invocation.run_id,
                execution.step_id,
                execution.step_index,
                (time.perf_counter() - decision_started_at) * 1000,
            )
            raise
        logger.debug(
            "LiveAgentStepExecution stage=decision_provider outcome=ok "
            "run_id={} step_id={} step_index={} elapsed_ms={:.1f}",
            execution.run.invocation.run_id,
            execution.step_id,
            execution.step_index,
            (time.perf_counter() - decision_started_at) * 1000,
        )
        return step_input

    async def _execute_step(
        self,
        execution: CommittedStepExecution,
        preparation: StepRuntimePreparation,
        canonical_code: str,
        *,
        intent_summary: str | None,
        reasoning_content: str | None,
        reasoning_continuity: ModelReasoningContinuity | None,
    ) -> StepExecutionReport:
        cancelled = cancelled_step_report(
            self._context_state.resident_state(self._context_id).run(self._run_id)
        )
        if cancelled is not None:
            return cancelled
        execution_started_at = time.perf_counter()
        logger.debug(
            "LiveAgentStepExecution stage=sandbox_execute operation=execute "
            "run_id={} step_id={} step_index={}",
            execution.run.invocation.run_id,
            execution.step_id,
            execution.step_index,
        )
        # Minted fresh here, from the compute phase's own budget, rather than
        # reusing the decision phase's (already possibly partially spent)
        # deadline: the two are independent sequential operations, and the
        # compute phase's existing fixed wall-clock cap
        # (runtime_operation_timeout_seconds) is unchanged by this split.
        compute_deadline = OperationDeadline(
            deadline_at=OccurredAt(
                float(self._clock()) + self._compute_operation_timeout_seconds
            )
        )
        if self._continue_pre_effect is not None:
            await self._continue_pre_effect.continue_pre_effect_authorizations(
                current_step_id=execution.step_id
            )
        try:
            with get_tracer().start_as_current_span("step.execute"):
                report = await self._sandbox.execute(
                    step_id=execution.step_id,
                    step_index=execution.step_index,
                    canonical_code=canonical_code,
                    runtime_context=preparation.portable_context(),
                    first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
                    syscall_handler=self._syscall_handler,
                    deadline=compute_deadline,
                )
        except SandboxExecDeadlineExceeded as deadline_kill:
            # EXEC-DEADLINE-RECOVERY-001: the sandboxed code simply had not
            # finished by the Step's own compute deadline -- nothing about the
            # sandbox itself is broken (SandboxExecDeadlineExceeded's own
            # docstring), so a fresh attempt at the same or corrected code can
            # still succeed. Exiting FAILED/CONTINUE (instead of letting this
            # propagate to the actor-crash/task_fault_policy.py FAIL_TASK path)
            # keeps the Task ACTIVE, mirroring the CONTEXT_OVERFLOW pattern
            # above (PROVIDER-OVERFLOW-002) exactly: repeated identical
            # failures are bounded by the no-progress limit, the same safety
            # valve every other Agent-correctable failure already relies on.
            #
            # DEADLINE-NEXT-INFER-001: exec_block already killed the
            # subprocess. Leaving `_started` True would send the next Step's
            # prepare_step at a dead ZMQ peer and never reach the input
            # resolver. Close only the sandbox port (not this execution:
            # LiveAgentStepExecution.close sets `_closed` and refuses the
            # next run) so the next run() boots a fresh process via start().
            logger.warning(
                "LiveAgentStepExecution stage=sandbox_execute outcome=deadline_expired "
                "run_id={} step_id={} step_index={} elapsed_ms={:.1f}",
                execution.run.invocation.run_id,
                execution.step_id,
                execution.step_index,
                (time.perf_counter() - execution_started_at) * 1000,
            )
            return await self._compute_deadline_failure(execution, deadline_kill)
        except SandboxComputeCeilingExceeded:
            raise
        except SandboxCrashError as crash:
            # SANDBOX-DEATH-001: the subprocess is gone. A fresh sandbox may
            # still finish the work; repeating the identical death observes
            # nothing new, which is what the no-progress limit ends.
            logger.warning(
                "LiveAgentStepExecution stage=sandbox_execute outcome=sandbox_stopped "
                "run_id={} step_id={} step_index={} elapsed_ms={:.1f}",
                execution.run.invocation.run_id,
                execution.step_id,
                execution.step_index,
                (time.perf_counter() - execution_started_at) * 1000,
            )
            await self._close_dead_sandbox(execution, stage="sandbox_execute")
            return self._sandbox_death_report(
                crash, await self._lost_process_facts(execution)
            )
        logger.debug(
            "LiveAgentStepExecution stage=sandbox_execute outcome=ok "
            "run_id={} step_id={} step_index={} elapsed_ms={:.1f}",
            execution.run.invocation.run_id,
            execution.step_id,
            execution.step_index,
            (time.perf_counter() - execution_started_at) * 1000,
        )
        return self._finalize_execution_report(
            execution,
            report,
            intent_summary=intent_summary,
            reasoning_content=reasoning_content,
            reasoning_continuity=reasoning_continuity,
        )

    async def _compute_deadline_failure(
        self,
        execution: CommittedStepExecution,
        deadline_kill: SandboxExecDeadlineExceeded,
    ) -> StepExecutionReport:
        await self._close_dead_sandbox(execution, stage="sandbox_execute")
        lost = await self._lost_process_facts(execution)
        return StepExecutionReport(
            exit=StepFailedExit(
                kind=StepExitKind.FAILED,
                error=StepError(
                    category=ErrorCategory.RESOURCE_EXHAUSTED,
                    developer=DeveloperDiagnostic(
                        summary=EXEC_DEADLINE_STEP_ERROR_SUMMARY
                    ),
                    agent_sentence=_with_lost_process(
                        exec_deadline_statement(
                            self._compute_operation_timeout_seconds
                        ),
                        lost,
                    ),
                    location=EXEC_DEADLINE_STEP_ERROR_LOCATION,
                    expected=True,
                ),
            ),
            transition=RunContinue(),
            # What the code printed before the kill is the Step's output.
            execution=deadline_kill.execution,
        )

    def _finalize_execution_report(
        self,
        execution: CommittedStepExecution,
        report: StepExecutionReport,
        *,
        intent_summary: str | None,
        reasoning_content: str | None,
        reasoning_continuity: ModelReasoningContinuity | None,
    ) -> StepExecutionReport:
        if isinstance(report.exit, StepFailedExit) and is_exec_deadline_stop_error(
            report.exit.error
        ):
            # The sandbox stopped the code and reported the raise; the bound
            # that applied is this side's to state.
            stopped = report.exit.error
            report = report.model_copy(
                update={
                    "exit": report.exit.model_copy(
                        update={
                            "error": stopped.model_copy(
                                update={
                                    "agent_sentence": exec_deadline_stop_statement(
                                        stopped.agent_sentence,
                                        self._compute_operation_timeout_seconds,
                                    )
                                }
                            )
                        }
                    )
                }
            )
        # The sandbox report carries execution evidence. Add the recorded
        # decision metadata after compute returns.
        if report.execution is not None:
            report = report.model_copy(
                update={
                    "execution": report.execution.model_copy(
                        update={
                            "intent_summary": intent_summary,
                            "reasoning_content": reasoning_content,
                            "reasoning_continuity": reasoning_continuity,
                        }
                    )
                }
            )
        if execution.mode is not StepMode.COMPRESSION:
            return report
        return _normalize_compaction_report(report, output_value=report.returned_string)

    def _handle_state_source(self) -> HandleStateSource:
        """The authorities that answer for this Job's Handles, in asking order.

        Built from the Job's committed state as it is when the Step's prompt
        is assembled: the Operation record first, then the Job-state authority
        registered for the Handle's type, then the driver on the Task's owner
        chain that holds the Handle's object.
        """

        return FirstAnswerHandleStateSource(
            sources=(
                OperationRecordStateSource(
                    operations=self._context_state.resident_state(
                        self._context_id
                    ).operations
                ),
                DurableControlStateSource(
                    authorities=self._handle_authorities,
                    handle_classes=self._handle_classes,
                ),
                DriverTableStateSource(
                    index=self._resource_authority_index,
                    chain=contribution_owner_chain(
                        context_lineage=self._context_lineage
                    ),
                    context_id=self._context_id,
                ),
            )
        )

    def _recovery_coordinates(self) -> AgentDataPlaneNamespaceRecovery | None:
        recovery = self._namespace_recovery
        if recovery is None:
            return None
        state = self._context_state.resident_state(self._context_id)

        def coordinate(message_id: str | None) -> StepSeq | None:
            if message_id is None:
                return None
            for step in state.steps:
                if (
                    step.terminal is not None
                    and str(step.terminal_message_id) == message_id
                ):
                    return step.seq
            return None

        return recovery.model_copy(
            update={
                "expected_step_index": coordinate(
                    recovery.expected_step_terminal_message_id
                ),
                "source_step_index": coordinate(
                    recovery.source_step_terminal_message_id
                ),
                "interrupted_calls": (
                    interrupted_step_calls(state)
                    if recovery.interrupted_step_unsaved
                    else ()
                ),
            }
        )

    async def _resolve_step_input(
        self,
        execution: CommittedStepExecution,
        namespace_observation: AgentDataPlaneNamespaceObservation,
        deadline: OperationDeadline | None,
        *,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion:
        recorded_input = await self._input_resolver.resolve_recorded_if_present(
            execution
        )
        if recorded_input is not None:
            # A committed decision's recorded outcome ignores any freshly
            # rendered snapshot, so skip rendering the prompt entirely.
            return recorded_input
        # First execution: compose the Data Plane once here (the Job-derived half
        # plus the live namespace observation) and hand it to the sole renderer.
        context = execution.agent_context
        started_at = execution.run.started_at
        if started_at is None:
            raise ValueError("Step execution requires the canonical Run start fact")
        snapshot = render_agent_prompt(
            context=context,
            run=execution.run,
            step_index=execution.step_index,
            prior_turns=execution.prior_turns,
            window_policy=execution.window_policy,
            namespace=namespace_observation,
            dashboard_assembly=execution.dashboard_assembly,
            require_complete_mailbox=execution.mode is not StepMode.NORMAL,
            full_required=execution.full_required,
            run_started_at=started_at,
            call_result=execution.call_result,
            namespace_recovery=self._recovery_coordinates(),
            invocation=execution.invocation,
        )
        request = execution.code_history_compaction
        if request is not None:
            source = (
                "[Compaction Source]\n"
                f"# source_step_range: {int(request.plan.source_step_range.start_step_index)}-{int(request.plan.source_step_range.end_step_index)}\n"
                f"{request.source_text}"
                + (
                    f"\n\nPrevious compaction failed: {request.previous_failure}"
                    if request.previous_failure
                    else ""
                )
            )
            snapshot = snapshot.model_copy(
                update={
                    # The selected source carries the history being compressed.
                    # Replaying retained turns adds history outside that prefix
                    # and can overflow the window this request is relieving.
                    "retained_turns": (),
                    "current_mailbox_content": snapshot.current_mailbox_content
                    + "\n\n"
                    + source,
                    "current_mailbox_segments": (
                        *snapshot.current_mailbox_segments,
                        PromptContentSegment(text=source),
                    ),
                }
            )
        # Stated on the first Step this residency renders, and on no later one.
        self._namespace_recovery = None
        return await self._input_resolver.resolve(
            execution,
            snapshot,
            deadline,
            execution_deadline,
        )

    async def _recover_dead_sandbox(
        self,
        execution: CommittedStepExecution,
        crash: SandboxCrashError,
        *,
        stage: str,
    ) -> StepExecutionReport:
        logger.warning(
            "LiveAgentStepExecution stage={} outcome=sandbox_stopped "
            "run_id={} step_id={} step_index={} error={}",
            stage,
            execution.run.invocation.run_id,
            execution.step_id,
            execution.step_index,
            crash,
        )
        await self._close_dead_sandbox(execution, stage=stage)
        return self._sandbox_death_report(
            crash, await self._lost_process_facts(execution)
        )

    async def _close_dead_sandbox(
        self,
        execution: CommittedStepExecution,
        *,
        stage: str,
    ) -> None:
        try:
            await self._sandbox.close()
        except Exception:
            logger.exception(
                "LiveAgentStepExecution stage={} outcome=dead_sandbox_close_failed "
                "run_id={} step_id={}",
                stage,
                execution.run.invocation.run_id,
                execution.step_id,
            )
        self._started = False

    async def _release_unreferenced(self) -> tuple[HeldResource, ...]:
        """Close what this Task's drivers hold that its namespace does not reference.

        The drivers on the Task's owner chain say what they hold for it; the
        bindings of the namespace this residency last published or restored
        say what the Task references. Nothing is closed before that namespace
        is known here.
        """

        referenced = self._referenced_bindings
        if referenced is None:
            return ()
        closed: list[HeldResource] = []
        for authority in self._resource_authority_index.run_resource_authorities(
            chain=contribution_owner_chain(context_lineage=self._context_lineage)
        ):
            held = authority.held_by(context_id=self._context_id, run_id=self._run_id)
            for resource in unreferenced_resources(held, referenced):
                try:
                    await authority.release_held(
                        resource, context_id=self._context_id, run_id=self._run_id
                    )
                except Exception:
                    logger.exception(
                        "LiveAgentStepExecution stage=release_unreferenced "
                        "outcome=release_failed run_id={} handle_type={}",
                        self._run_id,
                        resource.handle_type,
                    )
                    continue
                logger.debug(
                    "LiveAgentStepExecution stage=release_unreferenced "
                    "outcome=closed run_id={} handle_type={} identity={}",
                    self._run_id,
                    resource.handle_type,
                    dict(resource.identity),
                )
                closed.append(resource)
        return tuple(closed)

    async def _lost_process_facts(
        self, execution: CommittedStepExecution
    ) -> LostProcessFacts:
        """What the Host knows about a Step whose process is gone."""

        closed = await self._release_unreferenced()
        state = self._context_state.resident_state(self._context_id)
        return LostProcessFacts(
            restored_step_index=restored_step_index(state),
            closed_resources=closed,
            operations=lost_step_operations(state.operations, execution.step_id),
        )

    @staticmethod
    def _sandbox_death_report(
        crash: SandboxCrashError, lost: LostProcessFacts
    ) -> StepExecutionReport:
        """The one signature of a dead sandbox, beside what this death was.

        `summary` and `location` are what the consecutive-failure ceiling and
        the residency recovery match, so they stay fixed; the exit status is
        stated in `agent_sentence`, which neither reads.
        """

        return StepExecutionReport(
            exit=StepFailedExit(
                kind=StepExitKind.FAILED,
                error=StepError(
                    category=ErrorCategory.SANDBOX_FAILED,
                    developer=DeveloperDiagnostic(
                        summary=SANDBOX_DEATH_STEP_ERROR_SUMMARY
                    ),
                    agent_sentence=_with_lost_process(
                        sandbox_death_statement(crash), lost
                    ),
                    location=SANDBOX_DEATH_STEP_ERROR_LOCATION,
                    expected=True,
                ),
            ),
            transition=RunContinue(),
            # What the code printed before it died is the Step's output.
            execution=crash.execution,
        )

    def shown_namespace(self) -> AgentDataPlaneNamespaceObservation | None:
        return self._shown_namespace

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        """Dump the live namespace for publication, and close what it dropped.

        The dump is the moment the Host learns what the Task references, so it
        is where a session no binding names any more is closed. A buffer whose
        digest is in ``held_buffers`` is named by that digest.
        """

        payload = await self._sandbox.dump_namespace(held_buffers=held_buffers)
        generation = decode_generation(payload)
        self._referenced_bindings = generation.handle_bindings
        await self._release_unreferenced()
        return payload

    def _interrupted_step_unsaved(self) -> bool:
        return unsaved_interrupted_step(
            self._context_state.resident_state(self._context_id)
        )

    def start_without_namespace(
        self,
        *,
        expected_step_terminal_message_id: MessageId | None,
        environment_replaced: bool,
    ) -> None:
        unsaved = self._interrupted_step_unsaved()
        self._namespace_recovery = (
            AgentDataPlaneNamespaceRecovery(
                expected_step_terminal_message_id=expected_step_terminal_message_id,
                unrestored=AgentNamespaceUnrestoredReason.NO_READABLE_GENERATION
                if expected_step_terminal_message_id is not None
                else None,
                environment_replaced=environment_replaced,
                interrupted_step_unsaved=unsaved,
            )
            if expected_step_terminal_message_id is not None
            or environment_replaced
            or unsaved
            else None
        )

    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None:
        if self._closed:
            raise RuntimeError(
                "LiveAgentStepExecution.restore_namespace: runtime is closed"
            )
        if not self._started:
            if provider_stop_marked():
                await self._sandbox.close()
                raise SandboxCrashError(
                    "sandbox start refused: the host stop is already marked"
                )
            await self._sandbox.start()
            self._started = True
        generation = decode_generation(payload)
        plan = await plan_handle_recovery(
            generation.handle_bindings,
            handle_classes=self._handle_classes,
            authorities=self._handle_authorities,
            resource_authority_index=self._resource_authority_index,
            chain=contribution_owner_chain(context_lineage=self._context_lineage),
            context_id=self._context_id,
        )
        lost_value_graph = (
            AgentDataPlaneLostValueGraph(
                observation=generation.observation,
                reason=(
                    generation.unavailable.summary
                    if generation.unavailable is not None
                    else "generation unavailable"
                ),
            )
            if generation.availability is NamespaceGenerationAvailability.UNAVAILABLE
            else None
        )
        # A name the generation's checkpoint omitted is in its observation but
        # not in its value graph, so the restore does not bind it.
        omitted_names = (
            tuple(
                variable.public_path
                for variable in generation.observation.variables
                if variable.checkpoint_omission is not None
            )
            if lost_value_graph is None
            else ()
        )
        degraded = tuple(
            entry
            for entry in plan.report
            if entry.outcome is not AgentHandleRecoveryOutcome.RECONCILED
        )
        unsaved = self._interrupted_step_unsaved()
        self._namespace_recovery = (
            AgentDataPlaneNamespaceRecovery(
                expected_step_terminal_message_id=expected_step_terminal_message_id,
                source_step_terminal_message_id=source_step_terminal_message_id,
                environment_replaced=environment_replaced,
                lost_value_graph=lost_value_graph,
                omitted_names=omitted_names,
                handles=degraded,
                interrupted_step_unsaved=unsaved,
            )
            if lost_value_graph is not None
            or omitted_names
            or degraded
            or environment_replaced
            or source_step_terminal_message_id != expected_step_terminal_message_id
            or unsaved
            else None
        )
        stored_buffers = tuple(
            buffer
            for buffer in generation.value_graph_buffers
            if isinstance(buffer, bytes)
        )
        if len(stored_buffers) != len(generation.value_graph_buffers):
            raise ValueError(
                "LiveAgentStepExecution.restore_namespace: a read generation "
                "carries every buffer's bytes"
            )
        try:
            await self._sandbox.restore_namespace(
                dump_namespace(
                    NamespaceRestorePayload(
                        value_graph=generation.value_graph,
                        value_graph_buffers=stored_buffers,
                        handles=plan.handles,
                        previous_functions=generation.observation.functions,
                        previous_variables=generation.observation.variables,
                    )
                )
            )
        except Exception:
            self._namespace_recovery = AgentDataPlaneNamespaceRecovery(
                expected_step_terminal_message_id=expected_step_terminal_message_id,
                unrestored=AgentNamespaceUnrestoredReason.RESTORE_REFUSED,
                environment_replaced=environment_replaced,
                interrupted_step_unsaved=self._interrupted_step_unsaved(),
            )
            raise
        # The restored namespace is what the Task references now: a session
        # opened by a Step whose bindings were lost is in no generation.
        self._referenced_bindings = generation.handle_bindings
        await self._release_unreferenced()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._sandbox.close()


def _with_lost_process(lead: str, lost: LostProcessFacts) -> str:
    """Join a Step sentence with session and operation facts, when any exist."""

    detail = lost_process_statement(lost)
    return lead if not detail else f"{lead} {detail}"


def _decision_failure_report(failure: RecordedStepInputFailed) -> StepExecutionReport:
    summary = failure.error.developer.summary
    statement = failure.error.agent_sentence
    model_failure = recorded_model_request_failure(failure.error)
    if failure.error.code == ProviderErrorCode.CONTEXT_OVERFLOW.value:
        statement = step_sentence(StepSentence.CONTEXT_OVERFLOW)
        # PROVIDER-OVERFLOW-002: a context-overflow rejection is
        # Agent-correctable, not terminal. Exiting FAILED/CONTINUE
        # (instead of ERROR/FAIL below) keeps the Task ACTIVE so the
        # continuation builder's next derivation sees the same
        # STEP_FAILED enabling fact an ordinary retryable failure
        # produces, and forces a COMPRESSION Step exactly as a
        # measured/estimated threshold crossing would
        # (CurrentStateTaskContinuationCommandBuilder). If no
        # compactable prefix exists the Task keeps re-failing this
        # identical signature, observing nothing new, until the
        # no-progress limit ends the Run -- the same safety valve
        # every other Agent-correctable failure already relies on.
        return StepExecutionReport(
            exit=StepFailedExit(
                kind=StepExitKind.FAILED,
                error=StepError(
                    category=ErrorCategory.RESOURCE_EXHAUSTED,
                    developer=DeveloperDiagnostic(summary=summary),
                    agent_sentence=statement,
                    location="LiveAgentStepExecution.run.decision",
                    expected=True,
                    model_failure=model_failure,
                ),
            ),
            transition=RunContinue(),
        )
    if is_output_limit_stop(failure.error):
        cut_code = _decision_text(failure.error, OUTPUT_LIMIT_CODE_KEY)
        return _expected_decision_continuation(
            summary=_OUTPUT_LIMIT_SUMMARY,
            agent_sentence=(
                _OUTPUT_LIMIT_CODE_SENTENCE
                if cut_code
                else _OUTPUT_LIMIT_AGENT_SENTENCE
            ),
            unexecuted_output=cut_code,
        )
    if is_item_ceiling_stop(failure.error):
        return _expected_decision_continuation(
            summary=_ITEM_CEILING_SUMMARY,
            agent_sentence=_ITEM_CEILING_AGENT_SENTENCE,
            unexecuted_output=_decision_text(failure.error, ITEM_CEILING_TEXT_KEY),
        )
    if is_missing_native_tool_call(failure.error):
        return StepExecutionReport(
            exit=StepFailedExit(
                kind=StepExitKind.FAILED,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(
                        summary=_MISSING_NATIVE_TOOL_CALL_SUMMARY
                    ),
                    agent_sentence=statement,
                    location="LiveAgentStepExecution.run.decision",
                    expected=True,
                ),
            ),
            transition=RunContinue(),
        )
    return StepExecutionReport(
        exit=StepErroredExit(
            kind=StepExitKind.ERROR,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=statement,
                location="LiveAgentStepExecution.run.decision",
                model_failure=model_failure,
            ),
        ),
        transition=RunFail(
            error=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=statement,
                exit_code=1,
                model_failure=model_failure,
            ),
            origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
        ),
    )


def _parse_execution_code(
    execution: CommittedStepExecution,
    step_input: ModelCompletion,
) -> tuple[ParsedAgentCompletion, str] | StepExecutionReport:
    try:
        parsed_completion = _parse_step_input(execution, step_input)
    except ValueError as error:
        # A refusal that states its own sentence is worded for the Agent
        # by that sentence; the summary stays the log and signature text.
        parse_sentence = expected_failure_sentence(error)
        return StepExecutionReport(
            exit=StepFailedExit(
                kind=StepExitKind.FAILED,
                error=StepError(
                    category=ErrorCategory.INPUT_VALIDATION,
                    developer=DeveloperDiagnostic(summary=str(error)),
                    agent_sentence=parse_sentence
                    or stated_text_sentence(
                        None,
                        str(error),
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This code",
                    ),
                    location=COMPLETION_PARSE_ERROR_LOCATION,
                    expected=parse_sentence is not None,
                ),
            ),
            transition=RunContinue(),
        )
    canonical_code = parsed_completion.canonical_code
    if execution.mode is StepMode.COMPRESSION:
        try:
            canonical_code = canonicalize_code_history_compression_code(canonical_code)
        except ValueError as error:
            return StepExecutionReport(
                exit=StepFailedExit(
                    kind=StepExitKind.FAILED,
                    error=StepError(
                        category=ErrorCategory.INPUT_VALIDATION,
                        developer=DeveloperDiagnostic(summary=str(error)),
                        agent_sentence=step_sentence(
                            StepSentence.COMPRESSION_CODE, reason=str(error)
                        ),
                        location=COMPRESSION_CODE_ERROR_LOCATION,
                    ),
                ),
                transition=RunContinue(),
            )
    return parsed_completion, canonical_code


def _parse_step_input(
    execution: CommittedStepExecution,
    step_input: ModelCompletion,
) -> ParsedAgentCompletion:
    driver = execution.run.driver
    selected_model_id = driver.model_id or execution.settings.default_model_id
    if selected_model_id is None:
        raise ValueError(
            "LiveAgentStepExecution: LLM driver has no selected model; "
            f"step_id={execution.step_id!r}"
        )
    policy = (
        AgentCompletionParsePolicy.COMPRESSION
        if execution.mode is StepMode.COMPRESSION
        else AgentCompletionParsePolicy.NORMAL
    )
    return parse_agent_completion(
        step_input,
        policy=policy,
    )


def _normalize_compaction_report(
    report: StepExecutionReport,
    *,
    output_value: object,
) -> StepExecutionReport:
    """Convert the private return boundary into an ordinary continuing Step."""
    if not isinstance(report.exit, StepCompletedExit):
        return report
    execution = report.execution
    if (
        not isinstance(output_value, str)
        or output_value.strip() == ""
        or execution is None
        or execution.tool_calls
    ):
        return StepExecutionReport(
            exit=StepFailedExit(
                kind=StepExitKind.FAILED,
                error=StepError(
                    category=ErrorCategory.INPUT_VALIDATION,
                    developer=DeveloperDiagnostic(
                        summary=(
                            "Compression must produce one non-empty string and "
                            "no tool calls"
                        )
                    ),
                    agent_sentence=step_sentence(StepSentence.COMPRESSION_RESULT),
                    location=COMPRESSION_RESULT_ERROR_LOCATION,
                ),
            ),
            transition=RunContinue(),
            execution=execution,
        )
    compacted_output = StepOutput(value=None)
    compacted_execution = execution.model_copy(
        update={
            "execution_result": compacted_output,
            "code_history_compaction_result": output_value,
        }
    )
    return StepExecutionReport(
        exit=StepCompletedExit(
            kind=StepExitKind.COMPLETED,
            output=compacted_output,
        ),
        transition=RunContinue(),
        execution=compacted_execution,
    )


def _python_value_graph_slot(
    execution: CommittedStepExecution,
    python_value_id: PythonValueId | None,
) -> str:
    if python_value_id is None:
        return "python value"
    if (
        execution.goal_signature.arguments is not None
        and execution.goal_signature.arguments.python_value_id == python_value_id
    ):
        return "arguments"
    contract_ref = execution.goal_signature.return_contract
    if contract_ref is not None and contract_ref.python_value_id == python_value_id:
        return "return-contract"
    return "python value"


def _python_value_preparation_failure(
    execution: CommittedStepExecution,
    error: PythonValueUnavailable | PythonValueCorrupt,
) -> StepExecutionReport:
    python_value_id = error.python_value_id
    kind = "unavailable" if isinstance(error, PythonValueUnavailable) else "corrupt"
    slot = _python_value_graph_slot(execution, python_value_id)
    summary = (
        f"Run {slot} value graph is {kind}; python_value_id={str(python_value_id)!r}"
    )
    logger.warning(
        "LiveAgentStepExecution stage=prepare_step_runtime "
        "outcome=python_value_failure run_id={} step_id={} "
        "python_value_id={} kind={}",
        execution.run.invocation.run_id,
        execution.step_id,
        python_value_id,
        kind,
    )
    return StepExecutionReport(
        exit=StepErroredExit(
            kind=StepExitKind.ERROR,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=stated_text_sentence(
                    None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Step"
                ),
                location=PYTHON_VALUE_PREPARE_ERROR_LOCATION,
            ),
        ),
        transition=RunFail(
            error=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=stated_text_sentence(
                    None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
                ),
                exit_code=1,
            ),
            origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
        ),
    )


__all__ = [
    "PYTHON_VALUE_PREPARE_ERROR_LOCATION",
    "LiveAgentStepExecution",
    "SandboxStepPort",
    "StepInputResolver",
    "StepRuntimePreparationResolver",
]
