"""Durable CodeRuns owned by one Context.

A Context holds any number of CodeRuns at once. Each is submitted, claimed by
the resident process that runs it and settled exactly once; the running set is
not a queue, and a CodeRun never waits for another one to finish.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, NewType

from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.file_read_capture import CapturedSourceReads
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    SyscallName,
)
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.observability import FailedCallReason
from perdura.abi.plugin.media_delivery import MediaDeliveryReport
from perdura.abi.plugin.provider import (
    ModelCompletion,
    UsageMetrics,
)
from perdura.kernel.context.code_run_primitives import (
    OUTPUT_TAIL_CHARS,
    TRACEBACK_CHARS,
    CodeDecisionRequest,
    CodeRunStopPoint,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.context_sections import ContextEdit
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.events.models import EventActionId
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.execution.models import StepProgress
from perdura.kernel.execution.namespace_generation import NamespaceGenerationCommit
from perdura.kernel.execution.namespace_observation import StepNamespaceChangeCounts
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.execution.workspace_changes import WorkspaceChanges
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)
from perdura.kernel.messaging.idempotency import derive_downstream_command_id
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    EndpointId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SubscriptionId,
    WorkItemId,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)

if TYPE_CHECKING:
    from perdura.kernel.context.resolution import BuiltContext

CodeRunId = NewType("CodeRunId", str)
SUBMIT_CODE_RUN = CommandName("code_run.submit")


def code_run_id_of(command_id: CommandId) -> CodeRunId:
    """The identity of the CodeRun a command submits."""

    return CodeRunId(
        short_id_from_digest(
            ObjectKind.CODE_RUN, sha256_hex(f"code-run\x00{command_id}")
        )
    )


CODE_RUN_SETTLED = parse_message_name("code_run.settled")
CODE_RUN_GOAL_CHANGED = "The Context goal changed during this CodeRun"
CODE_RUN_STILL_RUNNING = parse_message_name("code_run.still_running")
INFERENCE_CONTEXT_FULL = parse_message_name("inference.context_full")

# A long-running CodeRun reminds its submitter after this much time without
# progress, and then after twice the previous interval.
DEFAULT_PROGRESS_REMINDER_SECONDS = 600.0
# The shortest reminder interval a submitter may ask for: reminders wake the
# model, so a smaller figure would only flood its context.
MIN_PROGRESS_REMINDER_SECONDS = 60.0
CODE_RUN_TITLE_CHARS = 200
# The model's own text an inference ended with, as later prompts show it.
INFERENCE_NOTE_CHARS = 8000
INFERENCE_NOTE_LIMIT = 32


def event_code_command_id(fired_message_id: MessageId) -> CommandId:
    return derive_downstream_command_id(fired_message_id, SUBMIT_CODE_RUN)


class ContextInferenceOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # The actual old Run identity is present only on retained records.
    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    operation_id: OperationId
    input_message_id: MessageId


class InferenceFigures(BaseModel):
    """Sparse evidence of a prefix change or the naming call of a released Run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    inference_id: OperationId
    run_id: RunId | None = None
    prefix_changed: bool = False
    # When the Inference ended, or was admitted while it is open.
    at: OccurredAt
    model_id: str | None
    usage: UsageMetrics | None = None


def inference_public_id(origin: ContextInferenceOrigin) -> InferenceAddress:
    """Project the existing execution address contract at its read boundary."""
    return InferenceAddress(
        str(origin.run_id if origin.run_id is not None else origin.operation_id)
    )


class InferencePhase(StrEnum):
    QUEUED = "queued"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"

    @property
    def unanswered(self) -> bool:
        """Whether it ended with its input unanswered, for another to go on with."""

        return self in {InferencePhase.FAILED, InferencePhase.PAUSED}


class InferenceLifecycle(BaseModel):
    """Current-state projection of an admission and its exact terminal fact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: InferencePhase = InferencePhase.QUEUED
    terminal_message_id: MessageId | None = None
    settled_at: OccurredAt | None = None
    failure: RunFailure | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _terminal_has_evidence(self) -> InferenceLifecycle:
        queued = self.phase is InferencePhase.QUEUED
        if queued != (self.terminal_message_id is None and self.settled_at is None):
            raise ValueError(
                "Inference lifecycle requires the exact terminal Message and time"
            )
        if not queued and (self.terminal_message_id is None or self.settled_at is None):
            raise ValueError("Terminal Inference requires its committed evidence")
        if (self.phase is InferencePhase.FAILED) != (self.failure is not None):
            raise ValueError("Only a failed Inference carries a failure")
        return self


class ReleasedRunState(StrEnum):
    """What the upgrade found of the released Run an Inference was.

    A Run told the Agent that created its Context what it delivered when it
    ended, so one that had not ended still owes that.
    """

    ENDED = "ended"
    # Its Host had stopped, and no released build would have restarted it.
    STOPPED = "stopped"
    GOES_ON = "goes_on"


class InferenceAdmission(BaseModel):
    """The immutable authority of an Inference, recorded before model dispatch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    origin: ContextInferenceOrigin
    admission_message_id: MessageId
    admitted_at: OccurredAt
    # On upgraded native history this is the actual first provider request
    # that proves the old admission ran as an Inference.
    legacy_proof_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    request_message_id: MessageId
    continued_from: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    additional_input_ids: tuple[MessageId, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    communication_origin: RunCommunicationOrigin | None = None
    model_id: str | None = None
    configuration_ref: RunConfigurationRef
    request_flags: RequestFlags
    interaction_mode: RunInteractionMode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    permission_goal_epoch: int = Field(ge=0)
    goal_revision: int = Field(ge=0)
    responsible_endpoint_id: EndpointId
    maintenance: bool = Field(default=False, exclude_if=lambda value: not value)
    prefix_changed: bool = Field(default=False, exclude_if=lambda value: not value)
    execution_skills: tuple[ExecutionSkillPin, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # The name a released build recorded for the Run this Inference was, with
    # what naming it cost.
    name: RunNameRecord | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    at_upgrade: ReleasedRunState | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # When the released Run this Inference was started: an Inference
    # otherwise starts at its first request.
    released_started_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Only the materialized projection has a lifecycle. Raw admission facts
    # stay immutable; the terminal Message advances this field.
    lifecycle: InferenceLifecycle | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Skill changes are derived from exact committed facts, not a mutation
    # of the initial pins in the admission. Empty means they were removed.
    current_execution_skills: tuple[ExecutionSkillPin, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def effective_skills(self) -> tuple[ExecutionSkillPin, ...]:
        return (
            self.execution_skills
            if self.current_execution_skills is None
            else self.current_execution_skills
        )


@dataclass(frozen=True)
class InferenceExecution:
    """The admitted request and its resolved content while the Host dispatches it."""

    admission: InferenceAdmission
    configuration: BuiltContext


class InferenceContextFull(InputFact):
    """An inference that ended because its context was full, its work unfinished.

    It asks for Maintenance, and is the input of the inference that goes on
    with the work afterwards.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_origin: ContextInferenceOrigin
    # The input the work answers, kept through every inference that ran full.
    input_message_id: MessageId
    conversation_reply_to: MessageId | None = None
    # What the continuing inference counts its progress on.
    progress_chain: str = Field(min_length=1)
    # Whether the chain closed its code tool before Maintenance.
    progress_limited: bool
    # The Maintenance it asks for. The work resumes on this input after it ends.
    maintenance_request_id: MessageId
    reason: str = Field(min_length=1)

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(
            kind=RequestSourceKind.INFERENCE,
            key=str(self.inference_origin.operation_id),
        )


class CodeRunOrigin(StrEnum):
    """Who submitted a CodeRun; execution is identical for all three."""

    INFERENCE = "inference"
    SUBSCRIPTION = "subscription"
    MAINTENANCE = "maintenance"


class UnreadableRow(BaseModel):
    """The kind and the key of a stored row that does not read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    key: str


class CodeRunSubmission(BaseModel):
    """What a CodeRun was asked to run. Its row is written once and stays."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId = Field(min_length=1)
    context_id: ContextId
    # The program, or for a firing the function that its program calls.
    canonical_code: str | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    event_action: EventActionId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    inputs: CodeRuntimePreparation
    goal_revision: int = Field(default=0, ge=0)
    inference_origin: ContextInferenceOrigin | None = None
    # Submitted by a Maintenance inference: its context edits are staged.
    maintenance: bool = Field(default=False, exclude_if=lambda value: not value)
    conversation_reply_to: MessageId | None = Field(
        default=None,
        validation_alias=AliasChoices("conversation_reply_to", "dashboard_reply_to"),
    )
    title: str | None = Field(
        default=None, min_length=1, max_length=CODE_RUN_TITLE_CHARS
    )
    notify: CodeRunNotify | None = None
    progress_reminder_seconds: float | None = Field(
        default=DEFAULT_PROGRESS_REMINDER_SECONDS, ge=MIN_PROGRESS_REMINDER_SECONDS
    )
    # The top-level names this program assigns, read from its syntax tree.
    write_names: tuple[str, ...] = ()
    # Running CodeRuns that write one of the same top-level names when this
    # one was admitted. Advisory: both run, sharing one namespace.
    name_collisions: tuple[CodeRunNameCollision, ...] = ()
    subscription_id: SubscriptionId | None = None
    # The row its subscription needs and cannot read. This code only says so,
    # and its submission paused the subscription.
    unreadable: UnreadableRow | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The received message a message-source subscription claimed and runs
    # this CodeRun for; absent for every other CodeRun.
    claimed_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The turn of its inference's tool loop that called the code tool. None
    # for a submission that ended its inference.
    inference_turn: int | None = Field(default=None, ge=0)
    # When the submission committed; the commit states it in the row.
    submitted_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _require_one_program(self) -> CodeRunSubmission:
        if (self.canonical_code is None) == (self.event_action is None):
            raise ValueError("A CodeRun holds its program or names its function")
        return self

    @property
    def inference_id(self) -> OperationId | None:
        return (
            None
            if self.inference_origin is None
            else self.inference_origin.operation_id
        )

    @property
    def origin(self) -> CodeRunOrigin:
        if self.maintenance:
            return CodeRunOrigin.MAINTENANCE
        if self.inference_origin is not None:
            return CodeRunOrigin.INFERENCE
        return CodeRunOrigin.SUBSCRIPTION

    @property
    def effective_notify(self) -> CodeRunNotify:
        if self.notify is not None:
            return self.notify
        if self.origin is CodeRunOrigin.SUBSCRIPTION:
            return CodeRunNotify.ON_FAILURE
        return CodeRunNotify.ALWAYS


class CodeRunNameCollision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    code_run_id: CodeRunId


class CodeRunLimit(BaseModel):
    """The flags code started under because narrower code was running."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    flags: RequestFlags
    beside: CodeRunId


class CodeRunShown(BaseModel):
    """One image, PDF page or text page a CodeRun's code showed the model.

    Copied from the fact its ``show`` call committed, so its reader rebuilds
    exactly what was shown from this record alone.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    # What was shown, as the model reads it: a file and its media type, or the
    # name of a shown value.
    shown: str = Field(min_length=1)
    # The shown file, for a file; what to show again to see it.
    path: str | None = None
    media: MediaRefBlock | None = None
    text: str | None = None
    offset: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    total: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    limit: int | None = Field(
        default=None, gt=0, exclude_if=lambda value: value is None
    )
    next_offset: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _one_kind(self) -> CodeRunShown:
        if (self.media is None) == (self.text is None):
            raise ValueError("A shown item is either media or a text page")
        return self


class CodeRunClaim(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    context_id: ContextId
    claim_id: MessageId
    goal_revision: int = Field(default=0, ge=0)
    # What people had asked of the Context when its lane took this code.
    control_revision: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    # Absent when the code runs under the flags of its own request.
    limit: CodeRunLimit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class CodeRunOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    NEEDS_DECISION = "needs_decision"


ENDED_WITH_ITS_CODE = (
    "not done: nobody had decided when this code ended, and only this code could "
    "use it. Its request is withdrawn; ask again if it is still needed"
)


class CodeRunOperationSummary(BaseModel):
    """One Operation a CodeRun committed, as its settlement reports it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    name: SyscallName
    outcome: OperationOutcome | None
    certainty: OperationOutcomeCertainty
    # It waited for a person, and only this code could use what it gives.
    ended_with_its_code: bool = Field(default=False, exclude_if=lambda value: not value)

    @property
    def ending(self) -> str:
        """How it ended, and for a stopped one whether it had started by then."""

        if self.certainty is OperationOutcomeCertainty.RUNNING:
            return "still running under its Handle"
        if self.outcome is None:
            return "unknown"
        if self.outcome not in {OperationOutcome.TIMED_OUT, OperationOutcome.CANCELLED}:
            return self.outcome.value
        if self.certainty is OperationOutcomeCertainty.NOT_STARTED:
            return f"{self.outcome.value} before it started"
        return f"{self.outcome.value} while it ran; it may have taken effect"

    @property
    def waits_for_approval(self) -> bool:
        """Whether it outlives its CodeRun: only a waiting call is unstarted then."""

        return (
            self.outcome is None
            and self.certainty is OperationOutcomeCertainty.NOT_STARTED
        )


class CodeRunStillRunning(InputFact):
    """A reminder that one CodeRun is still running, an Inbox input.

    An exceptional event can prompt a reminder between the timed ones.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    context_id: ContextId
    claim_id: MessageId
    ordinal: int = Field(ge=1)
    elapsed_seconds: float = Field(ge=0)
    title: str | None = None
    stopped_at: CodeRunStopPoint | None = None
    # Set when this reminder says the CodeRun's synchronous code has held the
    # Agent's event loop this long; `stopped_at` is where it holds it.
    blocked_loop_seconds: float | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    task_failure: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    failure_count: int = Field(default=1, ge=1, exclude_if=lambda value: value == 1)
    other_failure_lines: tuple[int, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    def applies_to(self, submission: CodeRunSubmission) -> bool:
        if self.task_failure is not None:
            return submission.effective_notify is not CodeRunNotify.NEVER
        return (
            self.blocked_loop_seconds is not None
            or submission.progress_reminder_seconds is not None
        )

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(kind=RequestSourceKind.CODE_RUN, key=str(self.code_run_id))


# After what interrupted a firing's code, its detail states the event and the code.
FIRING_EVENT_FOLLOWS = ". Its event was: "
FIRING_CODE_FOLLOWS = ". Its code was:\n"


class CodeRunSettled(InputFact):
    """A CodeRun ended. Its settlement row says how and holds the rest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(kind=RequestSourceKind.CODE_RUN, key=str(self.code_run_id))


class CodeRunSettlement(BaseModel):
    """How a CodeRun ended.

    It carries everything its reader needs: the value of the program's last
    expression, the tail of what it printed, the traceback of an uncaught
    failure and the Operations it committed, including any whose outcome is
    unknown.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim: CodeRunClaim
    inference_skill_pins: tuple[ExecutionSkillPin, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    outcome: CodeRunOutcome
    detail: str = ""
    result: PythonValueRef | HandleResultRef | None = None
    decision: CodeDecisionRequest | None = None
    conversation_reply_to: MessageId | None = None
    # The message a message-source subscription claimed and ran this CodeRun
    # for, copied from its submission so a judgment can show it.
    claimed_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Answers that came for waits this CodeRun lost with its process. The
    # inference that reads this settlement reads them with it.
    unread_answers: tuple[MessageId, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    value_excerpt: str | None = None
    # What the code left in me.context, against what it read; the Context
    # applies it at settlement and keeps it in its own fact, not here.
    context_edit: ContextEdit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The files this code read and had not reported; the Context records them
    # as one Operation at settlement and keeps them there, not here.
    source_reads: CapturedSourceReads | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Completed file observations with their own identities and byte sizes.
    # Settlement adds their Operations and retains the versions in Context state.
    captured_files: CapturedFileOperations | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What the Agent is told about its context edit: entries restored, edits
    # that apply only in Maintenance, edits another settlement overtook.
    context_notes: tuple[str, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # Bounded summary of workspace paths that changed while this CodeRun ran.
    workspace_changes: WorkspaceChanges | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    namespace_commit: NamespaceGenerationCommit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stdout_tail: str = Field(default="", max_length=OUTPUT_TAIL_CHARS)
    stderr_tail: str = Field(default="", max_length=OUTPUT_TAIL_CHARS)
    printed_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )
    traceback: str | None = Field(default=None, max_length=TRACEBACK_CHARS)
    exception_type: str | None = None
    failed_operation_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stopped_at: CodeRunStopPoint | None = None
    operations: tuple[CodeRunOperationSummary, ...] = ()
    progress: StepProgress | None = None
    # The Host ended this CodeRun and its calls itself, in an orderly stop.
    stopped_by_host: bool = Field(default=False, exclude_if=lambda value: not value)
    # Whether this settlement reached the consecutive limit, or paused its
    # subscription because its outcome is unknown.
    progress_limited: bool = False
    # The chain the limit counts within: one subscription's failures, or the
    # CodeRuns one inference submitted and those continuing after process loss.
    progress_chain: str | None = None
    # Whether the submitting inference was still waiting for this CodeRun and
    # received this settlement as its code tool result.
    claimed_inline: bool = False
    # Whether this settlement is an Inbox input for the model, decided once,
    # when the settlement commits.
    wakes: bool = False

    @model_validator(mode="after")
    def _validate_decision(self) -> CodeRunSettlement:
        if (self.outcome is CodeRunOutcome.NEEDS_DECISION) != (
            self.decision is not None
        ):
            raise ValueError("A CodeRun judgment outcome requires its decision request")
        if (
            self.namespace_commit is not None
            and self.outcome is CodeRunOutcome.INTERRUPTED
        ):
            # The namespace of a process that stopped is gone; every CodeRun
            # that ended in a live process commits what it left there.
            raise ValueError("An interrupted CodeRun cannot commit a namespace")
        return self

    def current_projection(self) -> CodeRunSettlement:
        """Keep settlement evidence after file facts have moved to Operations."""
        if self.source_reads is None and self.captured_files is None:
            return self
        return self.model_copy(update={"source_reads": None, "captured_files": None})


def ended_without_result(
    claim: CodeRunClaim,
    outcome: CodeRunOutcome,
    detail: str,
    *,
    exception_type: str | None,
    stopped_at: CodeRunStopPoint | None,
) -> CodeRunSettlement:
    """The end of a CodeRun whose program reported nothing: the Host states it.

    Code that has not started is cancelled or cannot be sent; code that has lost
    its process or was stopped in it.
    """

    return CodeRunSettlement(
        claim=claim,
        outcome=outcome,
        detail=detail,
        exception_type=exception_type,
        stopped_at=stopped_at,
    )


class InferenceNote(BaseModel):
    """The text one inference ended with: the model's own, sent to nobody."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    inference_id: OperationId
    input_message_id: MessageId | None = None
    text: str = Field(min_length=1, max_length=INFERENCE_NOTE_CHARS)
    at: OccurredAt


class CodeRunRecord(BaseModel):
    """One CodeRun from its submission to its settlement, kept after both.

    A settlement carries what its reader acts on; this record carries what a
    person finds the CodeRun by. Its code stays in the row of the submission.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The CodeRun's number in its Context. Executions recorded as Steps
    # before it keep theirs, so numbers never repeat.
    seq: int = Field(ge=0)
    code_run_id: CodeRunId
    submitted_message_id: MessageId
    submitted_at: OccurredAt
    origin: CodeRunOrigin
    title: str | None = Field(
        default=None, min_length=1, max_length=CODE_RUN_TITLE_CHARS
    )
    # The Inference that submitted it, and the turn that did.
    inference_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Retained execution evidence can still name its actual old Run.
    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    turn_message_id: MessageId | None = None
    subscription_id: SubscriptionId | None = None
    # The committed EventFired fact that triggered a subscription CodeRun.
    fired_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The damaged row it only tells of: its failure is no code of the Agent's.
    unreadable: UnreadableRow | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    claim_id: MessageId | None = None
    started_at: OccurredAt | None = None
    settled_message_id: MessageId | None = None
    settled_at: OccurredAt | None = None
    # Set once someone asked to cancel this CodeRun; the resident process
    # raises CancelledError in its tasks only.
    cancel_reason: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        exclude_if=lambda value: value is None,
    )
    # The WorkItems it changed, and the delegated one its Inference answers.
    work_item_ids: tuple[WorkItemId, ...] = ()
    limit: CodeRunLimit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What its code showed the model, in the order it showed it. The reader
    # of its settlement is given it once: in the code tool result, or with
    # the input that reports its end.
    shown: tuple[CodeRunShown, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # First top-level call in canonical_code, reduced to one display line.
    head_call: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # Per-class namespace changes recorded when this CodeRun committed a
    # namespace; None when no namespace was committed or recorded.
    namespace_change_counts: StepNamespaceChangeCounts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class CodeRunFigures(BaseModel):
    """What a sum over CodeRuns needs of each one, kept beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    seq: int
    code_run_id: CodeRunId
    inference_id: OperationId | None = None
    run_id: RunId | None = None
    turn_message_id: MessageId | None = None
    subscription_id: SubscriptionId | None = None
    fired_message_id: MessageId | None = None
    unreadable: UnreadableRow | None = None
    claim_id: MessageId | None = None
    submitted_at: OccurredAt
    started_at: OccurredAt | None = None
    settled_at: OccurredAt | None = None
    work_item_ids: tuple[WorkItemId, ...] = ()


def code_run_source(record: CodeRunRecord) -> str:
    """Whose CodeRun it is: an Inference's, or the subscription's that ran it."""

    return str(record.inference_id or record.subscription_id or "none")


def code_run_submitter(record: CodeRunRecord | CodeRunSubmission) -> RunId:
    """What a package reads as the Run of a call: the Inference that submitted the
    code, or the code itself without one."""

    return RunId(str(record.inference_id or record.code_run_id))


def code_run_public_execution_id(
    record: CodeRunRecord | CodeRunFigures,
) -> InferenceAddress | None:
    """Project an actual retained Run or current Inference address for views."""
    if record.run_id is not None:
        return InferenceAddress(str(record.run_id))
    return (
        None
        if record.inference_id is None
        else InferenceAddress(str(record.inference_id))
    )


# How a turn whose request failed in every call finished.
FAILED_REQUEST_FINISH_REASON = "error"


class InferenceTurnRecord(BaseModel):
    """One model request of an Inference: what it cost and what it submitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=0)
    message_id: MessageId
    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    inference_id: OperationId
    turn: int = Field(ge=0)
    requested_at: OccurredAt | None = None
    completed_at: OccurredAt
    model_id: str | None = None
    finish_reason: str = Field(min_length=1)
    maintenance: bool = Field(default=False, exclude_if=lambda value: not value)
    # The spend of each provider call this turn made, its own call last.
    usages: tuple[UsageMetrics | None, ...]
    # Why each call that did not complete the turn ended, in call order. Such
    # calls come first in `usages`; a failed request has no other. Empty when
    # there was none, and on a record written before the codes were kept.
    failure_codes: tuple[FailedCallReason, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    code_run_id: CodeRunId | None = None
    # For a turn without a CodeRun, the WorkItems its Inference served.
    work_item_ids: tuple[WorkItemId, ...] = ()
    # For an answer that could not run, its no-progress verdict and the chain
    # it counts on.
    progress_chain: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    progress: StepProgress | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def failed_call_count(self) -> int:
        """How many of its calls, the first ones, did not complete the turn."""

        if self.failure_codes:
            return len(self.failure_codes)
        completed = self.finish_reason != FAILED_REQUEST_FINISH_REASON
        return len(self.usages) - int(completed)


class TurnFigures(BaseModel):
    """What a sum over model answers needs of each one, kept beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    seq: int
    message_id: MessageId
    inference_id: OperationId
    run_id: RunId | None = None
    requested_at: OccurredAt | None = None
    completed_at: OccurredAt
    model_id: str | None = None
    maintenance: bool = False
    usages: tuple[UsageMetrics | None, ...] = ()
    failed_call_count: int = 0
    failure_codes: tuple[FailedCallReason, ...] = ()
    work_item_ids: tuple[WorkItemId, ...] = ()


def inference_turn_public_id(
    turn: InferenceTurnRecord | TurnFigures,
) -> InferenceAddress:
    """Project one recorded turn to the retained execution address contract."""
    return InferenceAddress(
        str(turn.run_id if turn.run_id is not None else turn.inference_id)
    )


@dataclass(frozen=True)
class RequestFinish:
    """How a model request finished and what each of its provider calls spent."""

    reason: str
    usages: tuple[UsageMetrics | None, ...]
    failure_codes: tuple[FailedCallReason, ...] = ()
    media: MediaDeliveryReport | None = None

    @classmethod
    def of_completion(cls, completion: ModelCompletion) -> RequestFinish:
        earlier = completion.prior_attempts
        return cls(
            completion.finish_reason,
            (*(attempt.usage for attempt in earlier), completion.usage),
            tuple(attempt.code for attempt in earlier),
            completion.media_delivery,
        )


class NamespaceWriter(BaseModel):
    """The CodeRun behind one claim that wrote a namespace name."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId
    code_run_id: CodeRunId
    title: str | None = None


class VariableLifetime(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    created_by: CodeRunId | None
    writes: int = Field(ge=1)
    removed_by: CodeRunId | None = None


class NamespaceView(BaseModel):
    """The resident namespace as the CodeRun settling ``claim_id`` left it.

    The observation names each writer by its claim; ``writers`` resolves
    those claims to their CodeRuns.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId
    # Earlier stores named the sole observation "singleton".
    key: str = Field(default="singleton", exclude_if=lambda key: key == "singleton")
    ordinal: int = Field(default=0, ge=0, exclude_if=lambda n: not n)
    lifetimes: tuple[VariableLifetime, ...] = Field(
        default=(), exclude_if=lambda items: not items
    )
    # The sandbox's own observation, as it reported it.
    observation: Annotated[
        JsonValue, ExternalProtocolData(protocol="sandbox.namespace-observation")
    ]
    writers: tuple[NamespaceWriter, ...] = ()

    def observed(self) -> AgentDataPlaneNamespaceObservation:
        return AgentDataPlaneNamespaceObservation.model_validate(self.observation)

    def writer(self, claim_id: str | None) -> NamespaceWriter | None:
        return next((item for item in self.writers if item.claim_id == claim_id), None)


class NamespaceChange(BaseModel):
    """What the CodeRun settling ``claim_id`` changed in the namespace.

    The whole stands in the row of `NamespaceView`; an earlier whole is the
    entries up to it, each laid over the one before.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId
    # A checkpoint replaces the delta at this position and carries its write counts.
    checkpoint: tuple[VariableLifetime, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Outside a checkpoint only entries that changed are present.
    changed: Annotated[
        JsonValue, ExternalProtocolData(protocol="sandbox.namespace-observation")
    ]
    # The names that are bound no more.
    removed: tuple[str, ...] = ()
    # The CodeRuns that wrote what changed.
    writers: tuple[NamespaceWriter, ...] = ()


class CodeGoalRevision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int = Field(ge=0)


CodeRunSubmission.model_rebuild()
