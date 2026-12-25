"""Durable CodeRuns owned by one Context.

A Context holds any number of CodeRuns at once. Each is submitted, claimed by
the resident process that runs it and settled exactly once; the running set is
not a queue, and a CodeRun never waits for another one to finish.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, NewType, Self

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
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.observability import FailedCallReason
from perdura.abi.plugin.provider import (
    ModelCompletion,
    UsageMetrics,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.context_sections import ContextEdit
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.execution.models import StepProgress
from perdura.kernel.execution.namespace_generation import NamespaceGenerationCommit
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.messaging.idempotency import derive_downstream_command_id
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    EndpointId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SubscriptionId,
    WorkItemId,
)
from perdura.primitive.identity_span import IdentitySpan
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


def code_run_id_forms(command_id: CommandId) -> tuple[CodeRunId, CodeRunId]:
    """Return the short CodeRun identity of a command and its pre-short form.

    A CodeRun submitted before the short form carries the command identity
    itself; a retry or replay of it must keep resolving to that stored run.
    """

    return (
        CodeRunId(
            short_id_from_digest(
                ObjectKind.CODE_RUN, sha256_hex(f"code-run\x00{command_id}")
            )
        ),
        CodeRunId(str(command_id)),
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
# How long synchronous code may hold its Agent's event loop before the model is
# told which CodeRun holds it and where.
CODE_LOOP_BLOCKED_SECONDS = 5.0
# The tail of each output stream a settlement keeps for its reader.
OUTPUT_TAIL_CHARS = 4000
TRACEBACK_CHARS = 8000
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


class NamingFigures(BaseModel):
    """What naming a released Run cost, kept beside the Inference it became."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    inference_id: OperationId
    run_id: RunId
    # When the Inference ended, or was admitted while it is open.
    at: OccurredAt
    model_id: str
    usage: UsageMetrics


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


class InferenceLifecycle(BaseModel):
    """Current-state projection of an admission and its exact terminal fact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: InferencePhase = InferencePhase.QUEUED
    terminal_message_id: MessageId | None = None
    settled_at: OccurredAt | None = None
    # The last position of the log when it ended: it was told what stood there.
    settled_position: LogPosition | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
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
    execution_skills: tuple[ExecutionSkillPin, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # The name a released build recorded for the Run this Inference was, with
    # what naming it cost.
    name: RunNameRecord | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The released Run this Inference was had not told the Agent that created
    # its Context what it delivered when its Host stopped.
    owes_results: bool = Field(default=False, exclude_if=lambda value: not value)
    # When the released Run this Inference was started, kept for one that
    # asked no model: an Inference otherwise starts at its first request.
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


class InferenceContextFull(BaseModel):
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
    # Whether the chain closed its code tool before Maintenance. Earlier facts
    # lack this verdict and the continuation reads it from the predecessor.
    progress_limited: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The Maintenance it asks for, named by the inference's last model request:
    # this message is the input of the work, and Maintenance does not take it.
    maintenance_request_id: MessageId
    reason: str = Field(min_length=1)


class CodeRunOrigin(StrEnum):
    """Who submitted a CodeRun; execution is identical for all three."""

    INFERENCE = "inference"
    SUBSCRIPTION = "subscription"
    MAINTENANCE = "maintenance"


class CodeRunSubmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId = Field(min_length=1)
    context_id: ContextId
    canonical_code: str = Field(min_length=1)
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
    # The received message a message-source subscription claimed and runs
    # this CodeRun for; absent for every other CodeRun.
    claimed_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Historical: earlier logs stored whether the submitting inference waited
    # inline. Ignored; the settlement decides it and records `claimed_inline`.
    awaited_inline: bool = Field(default=False, exclude_if=lambda value: not value)
    # The turn of its inference's tool loop that called the code tool. None
    # for a submission that ended its inference.
    inference_turn: int | None = Field(default=None, ge=0)
    # Set once someone asked to cancel this CodeRun; the resident process
    # raises CancelledError in its tasks only.
    cancel_reason: str | None = Field(default=None, min_length=1, max_length=500)
    # When the submission committed; absent from submissions committed before
    # running CodeRuns showed their running time.
    submitted_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_fields(cls, data: object) -> object:
        # Submissions committed before CodeRuns lost their absolute deadline,
        # and Maintenance code that read its revision from its arguments,
        # still decode from history; neither field applies any more.
        if isinstance(data, dict) and (
            "deadline_at" in data or "maintenance_input" in data
        ):
            retired = data.get("maintenance_input") is not None
            data = {
                key: value
                for key, value in data.items()
                if key not in {"deadline_at", "maintenance_input"}
            }
            if retired:
                data["maintenance"] = True
        return data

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
    # Where the next page of a text that did not fit starts.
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


class CodeDecisionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=2000)
    evidence: tuple[MessageId, ...] = Field(default=(), max_length=32)


class NeedsDecision(Exception):
    """Ask for a new inference after this code invocation settles."""

    def __init__(self, reason: str, *, evidence: Sequence[MessageId] = ()) -> None:
        self.request = CodeDecisionRequest(reason=reason, evidence=tuple(evidence))
        super().__init__(self.request.reason)


class CodeRunOperationSummary(BaseModel):
    """One Operation a CodeRun committed, as its settlement reports it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    name: SyscallName
    outcome: OperationOutcome | None
    certainty: OperationOutcomeCertainty

    @property
    def waits_for_approval(self) -> bool:
        """Whether it outlives its CodeRun: only a waiting call is unstarted then."""

        return (
            self.outcome is None
            and self.certainty is OperationOutcomeCertainty.NOT_STARTED
        )


class CodeRunStopPoint(BaseModel):
    """Where a CodeRun was when its process stopped running it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    line: int | None = Field(default=None, ge=1)
    text: str | None = None
    waiting_for: str | None = None


class CodeRunStillRunning(BaseModel):
    """A reminder that one CodeRun is still running, an Inbox input.

    The first comes after the CodeRun's reminder interval; each next one
    after twice the previous wait.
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


# After what interrupted a firing's code, its detail states the event and the code.
FIRING_EVENT_FOLLOWS = ". Its event was: "
FIRING_CODE_FOLLOWS = ". Its code was:\n"


class CodeRunSettlement(BaseModel):
    """The one fact that ends a CodeRun.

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
    namespace_commit: NamespaceGenerationCommit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stdout_tail: str = Field(default="", max_length=OUTPUT_TAIL_CHARS)
    stderr_tail: str = Field(default="", max_length=OUTPUT_TAIL_CHARS)
    traceback: str | None = Field(default=None, max_length=TRACEBACK_CHARS)
    exception_type: str | None = None
    stopped_at: CodeRunStopPoint | None = None
    operations: tuple[CodeRunOperationSummary, ...] = ()
    progress: StepProgress | None = None
    # False for a CodeRun that ended before any of its code could run.
    started: bool = Field(default=True, exclude_if=lambda value: value)
    # The Host ended this CodeRun and its calls itself, in an orderly stop.
    stopped_by_host: bool = Field(default=False, exclude_if=lambda value: not value)
    # Whether this settlement reached the consecutive limit, or paused its
    # subscription because its outcome is unknown.
    progress_limited: bool = False
    # The chain the limit counts within: one subscription's failures, or the
    # CodeRuns one inference submitted.
    progress_chain: str | None = None
    # Whether the submitting inference was still waiting for this CodeRun and
    # received this settlement as its code tool result.
    claimed_inline: bool = False
    # Whether this settlement is an Inbox input for the model, decided once by
    # the wake table when the settlement commits.
    wakes: bool = False

    @model_validator(mode="before")
    @classmethod
    def _derive_retired_wake(cls, data: object) -> object:
        if isinstance(data, dict) and "maintenance_output" in data:
            # Maintenance once returned its revision as the CodeRun's value.
            data = {k: v for k, v in data.items() if k != "maintenance_output"}
        # A settlement committed before the wake table woke its model exactly
        # when it carried a judgment or a conversation anchor.
        if isinstance(data, dict) and "wakes" not in data:
            return {
                **data,
                "wakes": data.get("decision") is not None
                or data.get("conversation_reply_to") is not None,
            }
        return data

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
    person finds the CodeRun by. Code stays in the submission it names.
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
    claim_id: MessageId | None = None
    started_at: OccurredAt | None = None
    settled_message_id: MessageId | None = None
    settled_at: OccurredAt | None = None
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


class CodeRunFigures(BaseModel):
    """What a sum over CodeRuns needs of each one, kept beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    seq: int
    code_run_id: CodeRunId
    inference_id: OperationId | None = None
    run_id: RunId | None = None
    turn_message_id: MessageId | None = None
    claim_id: MessageId | None = None
    submitted_at: OccurredAt
    started_at: OccurredAt | None = None
    settled_at: OccurredAt | None = None
    work_item_ids: tuple[WorkItemId, ...] = ()


def code_run_source(record: CodeRunRecord) -> str:
    """Whose CodeRun it is: an Inference's, or the subscription's that ran it."""

    return str(record.inference_id or record.subscription_id or "none")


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

    @classmethod
    def of_completion(cls, completion: ModelCompletion) -> RequestFinish:
        earlier = completion.prior_attempts
        return cls(
            completion.finish_reason,
            (*(attempt.usage for attempt in earlier), completion.usage),
            tuple(attempt.code for attempt in earlier),
        )


class NamespaceWriter(BaseModel):
    """The CodeRun behind one claim that wrote a namespace name."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId
    code_run_id: CodeRunId
    title: str | None = None


class NamespaceView(BaseModel):
    """The resident namespace as the CodeRun settling ``claim_id`` left it.

    The observation names each writer by its claim; ``writers`` resolves
    those claims to their CodeRuns.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId
    # The sandbox's own observation, as it reported it.
    observation: Annotated[
        JsonValue, ExternalProtocolData(protocol="sandbox.namespace-observation")
    ]
    writers: tuple[NamespaceWriter, ...] = ()

    def observed(self) -> AgentDataPlaneNamespaceObservation:
        return AgentDataPlaneNamespaceObservation.model_validate(self.observation)

    def writer(self, claim_id: str | None) -> NamespaceWriter | None:
        return next((item for item in self.writers if item.claim_id == claim_id), None)


class CodeGoalRevision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int = Field(ge=0)


class CodeRunState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    goal_revision: CodeGoalRevision = CodeGoalRevision(value=0)
    uses_stored_goal_revision: bool = False
    # Submitted and not yet settled, claimed or not.
    pending: tuple[CodeRunSubmission, ...] = ()
    # Claims of the CodeRuns a resident process is running now.
    running: tuple[CodeRunClaim, ...] = ()
    settled: tuple[CodeRunSettlement, ...] = ()
    # The latest inference notes, oldest first.
    notes: tuple[InferenceNote, ...] = ()
    # The namespace the latest committed CodeRun left.
    namespace_view: NamespaceView | None = None
    # Every CodeRun submitted, in submission order.
    records: tuple[CodeRunRecord, ...] = ()
    # Every completed Inference turn, in completion order.
    turns: tuple[InferenceTurnRecord, ...] = ()
    # One immutable request authority per admitted Inference.
    admissions: tuple[InferenceAdmission, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    def inference_admission(
        self, inference_id: OperationId
    ) -> InferenceAdmission | None:
        return _ADMISSIONS.of(
            self, lambda: {item.origin.operation_id: item for item in self.admissions}
        ).get(inference_id)

    def is_continued(self, inference_id: OperationId) -> bool:
        """Whether another Inference goes on with this one's work and input."""

        return inference_id in _CONTINUED.of(
            self,
            lambda: frozenset(
                item.continued_from
                for item in self.admissions
                if item.continued_from is not None
            ),
        )

    def admissions_reading(self, input_id: MessageId) -> tuple[InferenceAdmission, ...]:
        """The Inferences that read one input, in admission order.

        An Inference reads its own input and the inputs it took beside it,
        such as one an Inference that failed left for the next.
        """

        return _READING_ADMISSIONS.of(self, self._admissions_by_input).get(input_id, ())

    def _admissions_by_input(
        self,
    ) -> dict[MessageId, tuple[InferenceAdmission, ...]]:
        grouped: dict[MessageId, list[InferenceAdmission]] = {}
        for item in self.admissions:
            for input_id in dict.fromkeys(
                (item.origin.input_message_id, *item.additional_input_ids)
            ):
                grouped.setdefault(input_id, []).append(item)
        return {input_id: tuple(items) for input_id, items in grouped.items()}

    def admission_for_legacy_run(self, run_id: RunId) -> InferenceAdmission | None:
        """Resolve only the actual recorded historical Run identity."""

        return _RUN_ADMISSIONS.of(
            self,
            lambda: {
                item.origin.run_id: item
                for item in self.admissions
                if item.origin.run_id is not None
            },
        ).get(run_id)

    def inference_for_public_id(
        self, inference_id: InferenceAddress | RunId
    ) -> InferenceAdmission | None:
        """Resolve the current execution-address contract at its read boundary."""
        native = self.inference_admission(OperationId(str(inference_id)))
        retained = self.admission_for_legacy_run(RunId(str(inference_id)))
        if native is not None and retained is not None and native != retained:
            raise ValueError("Execution address ambiguously names two Inferences")
        return native if native is not None else retained

    def canonical_inference_address(
        self, inference_id: InferenceAddress
    ) -> InferenceAddress:
        """Normalize a read address to the one its recorded execution displays."""
        admission = self.inference_for_public_id(inference_id)
        if admission is None:
            return inference_id
        canonical = inference_public_id(admission.origin)
        if canonical != inference_id:
            # The returned address must also resolve unambiguously to this admission.
            self.inference_for_public_id(canonical)
        return canonical

    def admitted_inference_for_code_run(
        self, code_run_id: CodeRunId
    ) -> InferenceAdmission | None:
        """Find the actual Inference authority of this code, if it has one."""
        submission = self.submission(code_run_id)
        if submission is not None and submission.inference_origin is not None:
            origin = submission.inference_origin
            direct = self.inference_admission(origin.operation_id)
            if direct is not None:
                return direct
            if origin.run_id is None:
                raise ValueError("CodeRun requires its recorded Inference admission")
            return self.admission_for_legacy_run(origin.run_id)
        record = self.record(code_run_id)
        if record is None:
            return None
        if record.inference_id is not None:
            direct = self.inference_admission(record.inference_id)
            if direct is None:
                raise ValueError("CodeRun requires its recorded Inference admission")
            return direct
        if record.turn_message_id is not None:
            turn = self.turn(record.turn_message_id)
            if turn is not None:
                actual = self.inference_admission(turn.inference_id)
                if actual is not None:
                    return actual
        return (
            None
            if record.run_id is None
            else self.admission_for_legacy_run(record.run_id)
        )

    def _build_active_inference_index(self) -> tuple[InferenceAdmission, ...]:
        active = tuple(
            item
            for item in self.admissions
            if item.lifecycle is not None
            and item.lifecycle.phase is InferencePhase.QUEUED
        )
        if len(active) > 1:
            raise ValueError("A Context owns at most one active Inference")
        return active

    @model_validator(mode="after")
    def _require_unique_active_inference(self) -> Self:
        self.active_inference()
        return self

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> CodeRunState | None:
        """Carry active ownership through the Actor's validated changed span."""
        if not isinstance(previous, cls):
            return None
        admitted = cls.model_construct(set(fields), **fields)
        prior = previous.active_inference()
        span = spans.get("admissions")
        active = () if prior is None else (prior,)
        if span is None:
            if admitted.admissions is not previous.admissions:
                return None
        else:
            leaving = previous.admissions[span.start : span.previous_stop]
            arriving = admitted.admissions[span.start : span.resulting_stop]
            retained = tuple(
                item
                for item in active
                if all(item is not removed for removed in leaving)
            )
            introduced = tuple(
                item
                for item in arriving
                if item.lifecycle is not None
                and item.lifecycle.phase is InferencePhase.QUEUED
            )
            active = (*retained, *introduced)
            if len(active) > 1:
                # The whole validator supplies the same structured refusal.
                return None
        return admitted._remember_active(active)

    def active_inference(self) -> InferenceAdmission | None:
        active = _ACTIVE_INFERENCE.of(self, self._build_active_inference_index)
        return active[0] if active else None

    def model_copy(
        self, *, update: Mapping[str, object] | None = None, deep: bool = False
    ) -> Self:
        copied = super().model_copy(update=update, deep=deep)
        if not deep and copied.admissions is self.admissions:
            held = _ACTIVE_INFERENCE.held(self)
            if held is not None:
                copied._remember_active(held)
        return copied

    def _remember_active(self, active: tuple[InferenceAdmission, ...]) -> Self:
        remember_carried(
            _ACTIVE_INFERENCE,
            self,
            active,
            rebuilt=self._build_active_inference_index,
            name="native Inference lifecycle",
        )
        return self

    def with_inference_admission(self, admission: InferenceAdmission) -> CodeRunState:
        active = self.active_inference()
        if (
            admission.lifecycle is not None
            and admission.lifecycle.phase is InferencePhase.QUEUED
        ):
            if active is not None:
                raise ValueError("A Context already has an active Inference")
            active = admission
        return self.model_copy(
            update={"admissions": (*self.admissions, admission)}
        )._remember_active(() if active is None else (active,))

    def with_inference_lifecycle(
        self, inference_id: OperationId, lifecycle: InferenceLifecycle
    ) -> CodeRunState:
        current = self.active_inference()
        if current is None or current.origin.operation_id != inference_id:
            raise ValueError("Inference settlement requires its active admission")
        replacement = current.model_copy(update={"lifecycle": lifecycle})
        copied = self.model_copy(
            update={
                "admissions": tuple(
                    replacement if item is current else item for item in self.admissions
                )
            }
        )
        return copied._remember_active(
            (replacement,) if lifecycle.phase is InferencePhase.QUEUED else ()
        )

    def with_inference_configuration_ref(
        self, inference_id: OperationId, reference: RunConfigurationRef
    ) -> CodeRunState:
        """The active Inference goes on with another stored configuration."""

        current = self.active_inference()
        if current is None or current.origin.operation_id != inference_id:
            raise ValueError("Configuration change requires the active Inference")
        replacement = current.model_copy(update={"configuration_ref": reference})
        copied = self.model_copy(
            update={
                "admissions": tuple(
                    replacement if item is current else item for item in self.admissions
                )
            }
        )
        return copied._remember_active((replacement,))

    def with_inference_skills(
        self, inference_id: OperationId, pins: tuple[ExecutionSkillPin, ...]
    ) -> CodeRunState:
        if (
            not self.admissions
            or self.admissions[-1].origin.operation_id != inference_id
        ):
            raise ValueError(
                "Skill mutation requires the latest exact Inference admission"
            )
        current = self.admissions[-1]
        replacement = current.model_copy(update={"current_execution_skills": pins})
        active = self.active_inference()
        copied = self.model_copy(
            update={"admissions": (*self.admissions[:-1], replacement)}
        )
        return copied._remember_active(
            () if active is None else (replacement if active is current else active,)
        )

    def submission(self, code_run_id: CodeRunId) -> CodeRunSubmission | None:
        return next(
            (item for item in self.pending if item.code_run_id == code_run_id), None
        )

    def running_claim(self, claim_id: MessageId) -> CodeRunClaim | None:
        return next((item for item in self.running if item.claim_id == claim_id), None)

    def running_submission(self, claim_id: MessageId) -> CodeRunSubmission | None:
        claim = self.running_claim(claim_id)
        return None if claim is None else self.submission(claim.code_run_id)

    def record(self, code_run_id: CodeRunId) -> CodeRunRecord | None:
        position = self._positions.get(code_run_id)
        return None if position is None else self.records[position]

    def record_for_claim(self, claim_id: MessageId) -> CodeRunRecord | None:
        """The retained CodeRun whose execution used this claim identity."""
        return _CLAIM_RECORDS.of(
            self,
            lambda: {
                record.claim_id: record
                for record in self.records
                if record.claim_id is not None
            },
        ).get(claim_id)

    def settlement(self, code_run_id: CodeRunId) -> CodeRunSettlement | None:
        return _SETTLEMENTS.of(
            self, lambda: {item.claim.code_run_id: item for item in self.settled}
        ).get(code_run_id)

    def turn(self, message_id: MessageId) -> InferenceTurnRecord | None:
        return _TURNS.of(
            self, lambda: {item.message_id: item for item in self.turns}
        ).get(message_id)

    @property
    def _positions(self) -> dict[CodeRunId, int]:
        return _RECORD_POSITIONS.of(
            self,
            lambda: {
                item.code_run_id: index for index, item in enumerate(self.records)
            },
        )

    def with_record(self, record: CodeRunRecord) -> CodeRunState:
        position = self._positions[record.code_run_id]
        return self.model_copy(
            update={
                "records": (
                    *self.records[:position],
                    record,
                    *self.records[position + 1 :],
                )
            }
        )

    def unclaimed(self) -> tuple[CodeRunSubmission, ...]:
        running = {claim.code_run_id for claim in self.running}
        return tuple(item for item in self.pending if item.code_run_id not in running)

    def turns_for_inference(
        self, inference_id: OperationId
    ) -> tuple[InferenceTurnRecord, ...]:
        """Read model turns by the actual Inference identity."""
        return _INFERENCE_TURNS.of(self, self._turns_by_inference).get(inference_id, ())

    def records_for_inference(
        self, inference_id: OperationId
    ) -> tuple[CodeRunRecord, ...]:
        """Read the code submitted by the exact Inference."""
        return self._records_of_turns(self.turns_for_inference(inference_id))

    def turns_of(
        self, run_id: RunId | InferenceAddress
    ) -> tuple[InferenceTurnRecord, ...]:
        """Read the current external execution address or actual old Run."""
        admission = self.inference_for_public_id(run_id)
        if admission is not None:
            return self.turns_for_inference(admission.origin.operation_id)
        return _RUN_TURNS.of(self, self._turns_by_run).get(RunId(str(run_id)), ())

    def records_of(self, run_id: RunId | InferenceAddress) -> tuple[CodeRunRecord, ...]:
        return self._records_of_turns(self.turns_of(run_id))

    def _records_of_turns(
        self, turns: tuple[InferenceTurnRecord, ...]
    ) -> tuple[CodeRunRecord, ...]:
        return tuple(
            record
            for turn in turns
            if turn.code_run_id is not None
            and (record := self.record(turn.code_run_id)) is not None
        )

    def _turns_by_inference(self) -> dict[OperationId, tuple[InferenceTurnRecord, ...]]:
        grouped: dict[OperationId, list[InferenceTurnRecord]] = {}
        for turn in self.turns:
            grouped.setdefault(turn.inference_id, []).append(turn)
        return {identity: tuple(turns) for identity, turns in grouped.items()}

    def _turns_by_run(self) -> dict[RunId, tuple[InferenceTurnRecord, ...]]:
        grouped: dict[RunId, list[InferenceTurnRecord]] = {}
        for turn in self.turns:
            if turn.run_id is not None:
                grouped.setdefault(turn.run_id, []).append(turn)
        return {run_id: tuple(turns) for run_id, turns in grouped.items()}


CodeRunSubmission.model_rebuild()

_RECORD_POSITIONS: DerivedIndex[CodeRunState, dict[CodeRunId, int]] = DerivedIndex()
_CLAIM_RECORDS: DerivedIndex[CodeRunState, dict[MessageId, CodeRunRecord]] = (
    DerivedIndex()
)
_SETTLEMENTS: DerivedIndex[CodeRunState, dict[CodeRunId, CodeRunSettlement]] = (
    DerivedIndex()
)
_TURNS: DerivedIndex[CodeRunState, dict[MessageId, InferenceTurnRecord]] = (
    DerivedIndex()
)
_INFERENCE_TURNS: DerivedIndex[
    CodeRunState, dict[OperationId, tuple[InferenceTurnRecord, ...]]
] = DerivedIndex()
_RUN_TURNS: DerivedIndex[CodeRunState, dict[RunId, tuple[InferenceTurnRecord, ...]]] = (
    DerivedIndex()
)
_ACTIVE_INFERENCE: DerivedIndex[CodeRunState, tuple[InferenceAdmission, ...]] = (
    DerivedIndex()
)
_ADMISSIONS: DerivedIndex[CodeRunState, dict[OperationId, InferenceAdmission]] = (
    DerivedIndex()
)
_CONTINUED: DerivedIndex[CodeRunState, frozenset[OperationId]] = DerivedIndex()
_READING_ADMISSIONS: DerivedIndex[
    CodeRunState, dict[MessageId, tuple[InferenceAdmission, ...]]
] = DerivedIndex()
_RUN_ADMISSIONS: DerivedIndex[CodeRunState, dict[RunId, InferenceAdmission]] = (
    DerivedIndex()
)
