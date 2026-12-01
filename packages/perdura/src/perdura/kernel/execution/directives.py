"""Closed process-local directives crossing the ContextActor and PythonRuntimeActor boundary."""

from __future__ import annotations

from typing import Self

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.file_read_capture import CapturedFileRead
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.notice.agent_context import AgentContext, AgentPromptWindowPolicy
from perdura.kernel.context.file_permissions import CurrentFilePolicy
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
from perdura.kernel.execution.invocation_boundary import InvocationBoundary
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    HandleTypeNames,
    StepExecutionRecord,
    StepExit,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationRef,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
)
from perdura.kernel.run.commands import RunTransition
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, model_validator


class ExecuteCommittedStep(BaseModel):
    """One exact Step activation that already has a committed step.started fact."""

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
    # The Step's own recorded window (PROMPT-TAIL-005): the sole source
    # render_agent_prompt retains turns by, replacing the executor-level
    # policy built once at composition.
    window_policy: AgentPromptWindowPolicy
    mode: StepMode = StepMode.NORMAL
    code_history_compaction: CodeHistoryCompactionRequest | None = None
    # None when this execution carries no Dashboard-only companion.
    dashboard_assembly: DashboardAssemblyFacts | None = None
    occurred_at: OccurredAt
    # Step admission no longer forces a FULL segment. `None` leaves the
    # choice to the renderer's own NO_ANCHOR fallback, which is Step 0 and a
    # window jump, or to an interrupted-Step recovery that shows the actual
    # current bindings.
    full_required: FullStateReason | None = None
    # The previous Step's call result when that call is replayed: this
    # Step's observation, with its outputs already out of the Mailbox. None
    # otherwise, and on a Step whose decision is already recorded.
    call_result: CallResult | None = None
    # The facts `[Invocation]` states when this Step is an invocation
    # boundary of the Context's conversation; None on every other Step.
    invocation: InvocationBoundary | None = None

    @model_validator(mode="after")
    def _require_mode_input(self) -> Self:
        expects_compaction = self.mode is StepMode.COMPRESSION
        if expects_compaction != (self.code_history_compaction is not None):
            raise ValueError(
                "ExecuteCommittedStep.code_history_compaction must be present "
                "exactly for a compression Step"
            )
        return self

    @model_validator(mode="after")
    def _require_source_identity_uniqueness(self) -> Self:
        source_ids = tuple(
            visible.meta.message_id for visible in self.agent_context.visible_messages
        )
        if len(source_ids) != len(set(source_ids)):
            raise ValueError(
                "ExecuteCommittedStep.agent_context.visible_messages: canonical "
                "source MessageIds "
                f"must be unique; source_ids={source_ids!r}"
            )
        return self


class RunRebindAuthority(BaseModel):
    """Current construction inputs binding one native Run residency.

    `runtime_projection.same_runtime_binding` compares these inputs while
    excluding the Run's evolving execution history. Start-only retention
    inputs are added by `RunActivation` from the newest canonical state.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run: RunRecord
    goal_signature: ContextGoalSignature
    attempt: AttemptOrdinal
    settings: ExecutionSettings
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    file_policy: CurrentFilePolicy


class RunActivation(RunRebindAuthority):
    """Complete committed input for constructing one volatile Run attempt.

    The fields below are consumed only while a child starts, by
    `perdura.infra.runtime.execution.python_runtime_factory`: the generation
    references decide which directories `remove_orphans` deletes and the media
    digests decide which artifacts are pruned. They are derived in the
    child-start path from the newest committed state rather than carried by a
    supervision pass.
    """

    owned_generation_references: tuple[NamespaceGenerationRef, ...] = ()
    # The Context lineage's retained generations, head first: what the first
    # Step restores, whichever Run owns each.
    recovery_generations: tuple[NamespaceLineageEntry, ...] = ()
    referenced_media_digests: frozenset[str] = frozenset()


class StepExecutionReport(BaseModel):
    """Pure StepExecutor outcome before the parent commits its domain facts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    exit: StepExit
    transition: RunTransition
    execution: StepExecutionRecord | None = None
    returned_string: str | None = None
    namespace_manifest_sha256: NamespaceManifestChecksum | None = None
    # The complete (any-depth) Handle-type set the freshly published
    # generation's own `handle_bindings` names, filled in by
    # `PublishedStepNamespaceGenerations.publish()`. Read alongside the
    # one-level `execution.namespace_observation.handles` by
    # `first_reachable_handle_types` -- a union, not a
    # replacement, so a `FRESH_PER_STEP` residency that never populates this
    # field still discloses a bare Handle the observation itself carries.
    namespace_handle_types: HandleTypeNames = ()
    # Whole-file write captures the sandbox's `_sandboxed_*` interceptors
    # ledgered for this Step attempt, flushed once with the Step's
    # exec_result. `decide_record_step_exit` lands each as a typed Operation in
    # the existing Operation authority, in the same atomic commit as the Step's
    # terminal fact. A process crash between capture and this report never
    # reaches here, so that Step's ledger is lost with the rest of the attempt
    # -- an accepted loss, not a second persistence path to avoid it.
    captured_file_writes: tuple[CapturedFileWrite, ...] = ()
    # Read-operation captures the sandbox's `_sandboxed_*` interceptors
    # ledgered for this Step attempt (write capture applied to the read
    # direction), flushed once with the Step's
    # exec_result alongside `captured_file_writes`. `decide_record_step_exit`
    # lands each as a typed Operation in the existing Operation authority, in
    # the same atomic commit as the Step's terminal fact.
    captured_file_reads: tuple[CapturedFileRead, ...] = ()
    # What one `scandir` traversal of the Task workdir saw change since the
    # previous Step's traversal, flushed with the same `exec_result`. The
    # capture ledgers above see content but only for a write that crossed a
    # patched Python name; this sees a shell-written file as a path and a
    # size. `decide_record_step_exit` reads the two together to build the one
    # write receipt the next Step observes; neither is landed in the
    # Operation authority from here.
    workdir_delta: WorkdirSnapshotDelta = WorkdirSnapshotDelta()
    # Salvaged source of an output-limit reply. Empty for every other exit.
    # The report text when this exit has no execution record.
    unexecuted_output: str = ""

    @model_validator(mode="after")
    def _require_generation_for_recorded_execution_only(self) -> Self:
        if self.namespace_manifest_sha256 is not None and self.execution is None:
            raise ValueError(
                "StepExecutionReport.namespace_manifest_sha256 requires execution"
            )
        return self


__all__ = [
    "ExecuteCommittedStep",
    "RunActivation",
    "RunRebindAuthority",
    "StepExecutionReport",
]
