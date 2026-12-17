"""Narrow live execution adapter consumed by the volatile PythonRuntimeActor."""

from __future__ import annotations

from typing import Protocol, Self

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
)
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.execution.agent_observation_rendering import CallResult
from perdura.kernel.execution.agent_prompt import AgentGenerationTurn
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.agent_prompt_segments import FullStateReason
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionRequest,
)
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    StepExecutionReport,
)
from perdura.kernel.execution.invocation_boundary import InvocationBoundary
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.execution.namespace_generation import NamespacePayloadChecksum
from perdura.kernel.execution.step_namespace_generations import (
    StepNamespaceGenerations,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, model_validator


class CommittedStepExecution(BaseModel):
    """The complete capability-free input visible to one live Step runtime."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run: RunRecord
    goal_signature: ContextGoalSignature
    attempt: AttemptOrdinal
    step_id: StepId
    step_index: StepSeq
    step_started_message_id: MessageId
    agent_context: AgentContext
    settings: ExecutionSettings
    prior_turns: tuple[AgentGenerationTurn, ...]
    # The Step's own recorded window (PROMPT-TAIL-005): render_agent_prompt
    # retains turns by this value rather than by an executor-level policy
    # built once at composition, which is what let a context-overflow
    # recovery Step's two readers of the window disagree.
    window_policy: AgentPromptWindowPolicy
    mode: StepMode = StepMode.NORMAL
    code_history_compaction: CodeHistoryCompactionRequest | None = None
    dashboard_assembly: DashboardAssemblyFacts | None = None
    occurred_at: OccurredAt
    # The owning Task's own first-ACTIVE-transition timestamp, copied verbatim
    # from the directive by `CommittedStepExecutor.execute` below. See
    # `ExecuteCommittedStep.task_started_at` (directives.py) for the durable
    # source and immutability contract.
    full_required: FullStateReason | None = None
    # The previous Step's call result when that call is replayed: this
    # Step's observation, with its outputs already out of the Mailbox. None
    # otherwise, and on a Step whose decision is already recorded.
    call_result: CallResult | None = None
    # The facts `[Invocation]` states on an invocation boundary Step.
    invocation: InvocationBoundary | None = None

    @model_validator(mode="after")
    def _require_mode_input(self) -> Self:
        expects_compaction = self.mode is StepMode.COMPRESSION
        if expects_compaction != (self.code_history_compaction is not None):
            raise ValueError(
                "CommittedStepExecution.code_history_compaction must be present "
                "exactly for a compression Step"
            )
        return self


class LiveStepExecution(Protocol):
    """Minimal Agent/strategy/sandbox capability owned by one PythonRuntimeActor."""

    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport: ...

    def shown_namespace(self) -> AgentDataPlaneNamespaceObservation | None: ...

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes: ...

    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None: ...

    def start_without_namespace(
        self,
        *,
        expected_step_terminal_message_id: MessageId | None,
        environment_replaced: bool,
    ) -> None: ...

    async def close(self) -> None: ...


class CommittedStepExecutor:
    """Bind one live runtime to exactly one committed Task attempt."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        attempt: AttemptOrdinal,
        runtime: LiveStepExecution,
        generations: StepNamespaceGenerations,
    ) -> None:
        self._context_id = context_id
        self._run_id = run_id
        self._attempt = attempt
        self._runtime = runtime
        self._generations = generations
        self._restore_attempted = False
        self._closed = False

    async def execute(
        self,
        directive: ExecuteCommittedStep,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        if self._closed:
            raise RuntimeError(
                "CommittedStepExecutor.execute: executor is closed; "
                f"run_id={self._run_id!r} attempt={self._attempt!r}"
            )
        if (directive.run.invocation.context_id, directive.run.invocation.run_id) != (
            self._context_id,
            self._run_id,
        ):
            raise ValueError(
                "CommittedStepExecutor.execute: Context/Run identity mismatch; "
                f"expected={self._run_id!r} "
                f"actual={directive.run.invocation.run_id!r}"
            )
        if directive.attempt != self._attempt:
            raise ValueError(
                "CommittedStepExecutor.execute: stale or foreign attempt; "
                f"run_id={self._run_id!r} expected={self._attempt!r} "
                f"actual={directive.attempt!r}"
            )
        carries_namespace = directive.mode is not StepMode.COMPRESSION
        if carries_namespace and not self._restore_attempted:
            await self._generations.restore(self._runtime, step_id=directive.step_id)
            self._restore_attempted = True
        execution = CommittedStepExecution(
            goal_signature=directive.goal_signature,
            run=directive.run,
            attempt=directive.attempt,
            step_id=directive.step_id,
            step_index=directive.step_index,
            step_started_message_id=directive.step_started_message_id,
            agent_context=directive.agent_context,
            settings=directive.settings,
            prior_turns=directive.prior_turns,
            window_policy=directive.window_policy,
            mode=directive.mode,
            code_history_compaction=directive.code_history_compaction,
            dashboard_assembly=directive.dashboard_assembly,
            occurred_at=directive.occurred_at,
            full_required=directive.full_required,
            call_result=directive.call_result,
            invocation=directive.invocation,
        )
        report = StepExecutionReport.model_validate(
            await self._runtime.run(
                execution,
                execution_deadline=execution_deadline,
            )
        )
        if not carries_namespace:
            return report
        return await self._generations.publish(
            self._runtime,
            directive=directive,
            report=report,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._runtime.close()


def build_committed_step_executor(
    *,
    context_id: ContextId,
    run_id: RunId,
    attempt: AttemptOrdinal,
    runtime: LiveStepExecution,
    generations: StepNamespaceGenerations,
) -> CommittedStepExecutor:
    """Composition-root factory for the PythonRuntimeActor StepExecutor capability."""

    return CommittedStepExecutor(
        context_id=context_id,
        run_id=run_id,
        attempt=attempt,
        runtime=runtime,
        generations=generations,
    )


__all__ = [
    "CommittedStepExecution",
    "CommittedStepExecutor",
    "LiveStepExecution",
    "build_committed_step_executor",
]
