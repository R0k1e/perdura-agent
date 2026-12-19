"""Canonical immutable evidence produced at a Python Step boundary."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum, unique
from hashlib import sha256
from typing import Annotated, Literal, NewType, Self

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.abi.execution.syscall import SyscallErrorCode
from perdura.abi.plugin.provider import (
    ModelReasoningContinuity,
    ProviderErrorCategory,
    ProviderErrorCode,
)
from perdura.abi.plugin.upstream_error import UpstreamErrorText
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.execution.namespace_generation import NamespaceManifestChecksum
from perdura.kernel.execution.namespace_observation import (
    StepNamespaceChangeCounts,
    StepNamespaceObservation,
)
from perdura.kernel.execution.public_value_projection import PythonValuePublicProjection
from perdura.kernel.execution.runtime_context import RecordedStepRuntimeContext
from perdura.kernel.execution.step_interruption import (
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.execution.step_observation_delta import StepObservationWires
from perdura.kernel.execution.step_sentences import AgentSentence
from perdura.kernel.run.boundary_refusal import RunBoundaryRefusal
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

AttemptOrdinal = NewType("AttemptOrdinal", Annotated[int, Field(ge=1)])


@unique
class ErrorCategory(StrEnum):
    INPUT_VALIDATION = "input_validation"
    POLICY_DENIED = "policy_denied"
    EXECUTION_FAILED = "execution_failed"
    SANDBOX_FAILED = "sandbox_failed"
    RESOURCE_EXHAUSTED = "resource_exhausted"
    # The existing Host folder a workspace works in is gone; nothing starts there.
    WORKSPACE_FOLDER_MISSING = "workspace_folder_missing"
    UNKNOWN = "unknown"


@unique
class CancellationReason(StrEnum):
    USER_REQUESTED = "user_requested"
    PARENT_CANCELLED = "parent_cancelled"
    SHUTDOWN = "shutdown"
    POLICY = "policy"


@unique
class CancellationMode(StrEnum):
    """How a Task runtime must settle a cancellation request."""

    GRACEFUL = "graceful"
    HARD = "hard"


@unique
class CancellationModeOrigin(StrEnum):
    """How a HARD cancellation Command was reached.

    Mirrors ``TaskRestartRequester``: a reader of a hard-cancelled Step's
    terminal fact can distinguish an Agent's deliberate ``task.cancel(mode=
    "hard")`` from an operator Stop whose settlement did not complete inside
    ``cancellation_escalation_seconds`` (CANCELLED-STEP-011).
    """

    REQUESTED = "requested"
    ESCALATED = "escalated"


@unique
class StepTerminalKind(StrEnum):
    """How one durable Step ended, as its materialized record states it.

    The same distinction `StepExitKind` draws at the Command boundary, at the
    boundary that reads the settled Step. `FAILED` is the Agent-correctable
    terminal: the Run stays alive and takes another Step unless the
    no-progress limit ends it through that Step's own transition. `ERROR` is
    the terminal that ends the Task -- with `task.failed`, or with
    `task.cancelled` when the Task had already entered `CANCELLING` -- so no
    later Step of that Task exists to read it.
    """

    COMPLETED = "completed"
    FAILED = "failed"
    ERROR = "error"
    CANCELLED = "cancelled"


class ModelRequestFailure(BaseModel):
    """What one failed model request stated, typed.

    The provider's code, the attempts when retries were exhausted, and the
    upstream's own error text as its adapter captured and masked it. A person
    reads the reason from the code; the upstream text is the detail beside it.
    The remaining fields are the technical detail of the same failure: its
    category, the exception type and message its adapter stated under the
    mask, the HTTP status, the reply shape it rejected, how long the request
    ran and how many provider calls it made.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: ProviderErrorCode
    attempts: Annotated[int, Field(ge=1)] | None = None
    upstream: UpstreamErrorText | None = None
    category: ProviderErrorCategory | None = None
    cause_type: str | None = None
    cause: str | None = None
    status: int | None = None
    response_shape: str | None = None
    elapsed_ms: Annotated[float, Field(ge=0)] | None = None
    calls: Annotated[int, Field(ge=1)] | None = None


def omit_absent_model_failure(
    dumped: object, model_failure: ModelRequestFailure | None
) -> dict[str, object]:
    """A failure without a model request serializes as it did before the field."""

    if not isinstance(dumped, dict):
        raise TypeError(
            f"a failure's model dump is a mapping; actual={type(dumped).__name__}"
        )
    fields = {str(key): value for key, value in dumped.items()}
    if model_failure is None:
        fields.pop("model_failure", None)
    return fields


class StepError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category: ErrorCategory
    # What logs and the Dashboard read: it may carry a file or function
    # prefix, a "key=value" context tail and identifiers.
    developer: DeveloperDiagnostic
    # The one sentence every Agent-visible path reads, assigned where the
    # error is built: no module path, function name, exception repr or
    # internal identifier (MBX-014). An exception in the Agent's own code is
    # stated as its line, code, type and message, which locate that bug.
    agent_sentence: AgentSentence
    location: str
    # REJECTION-CONTRACT-001/002: the qualified Tool or Handle-method name the
    # failing Agent code line was calling, when that line already names one
    # tracked call (infra.runtime.sandbox.process_ipc matches the raising
    # line against the Step's own recorded ToolCallRecord.source_line).
    # None for an ordinary Python bug that names no tracked call, and for
    # every kernel-refusal location that carries no Agent code line at all.
    invoked_name: str | None = None
    # REJECTION-CONTRACT-004: the reference set of this Step's own code -- the
    # literal dotted attribute-call targets a static walk of its canonical_code
    # named, in source order, deduplicated
    # (perdura.abi.tool.documentation_snapshot.canonical_code_attribute_call_targets).
    # Derived at the same boundary and for the same reason as invoked_name
    # above: canonical_code is in hand there, and carrying the bounded names it
    # yields lets the pure guide layer render each undisclosed contract without
    # reaching across to another Message. The code itself is deliberately not
    # carried -- StepExecutionRecord.canonical_code is its one authority, and an
    # unbounded string has no business on every failure fact. Empty for a
    # kernel refusal, and for any failure whose Step code could not be walked.
    referenced_call_targets: tuple[str, ...] = ()
    # HOLD-001/HOLD-003: for a refused Task boundary, every WorkItem
    # holding it, why each one does, and the action class each admits.
    # Both texts above are rendered from this value by the refusing admission
    # point; nothing reads it back out of that prose. None for every other
    boundary_refusal: RunBoundaryRefusal | None = None
    # Recorded on Steps whose `return` was refused before a return stopped
    # settling a goal: the block ran and the return failed at its own line.
    # Read instead of either text; no Step records it now.
    return_not_taken: bool = False
    # EXPFAIL-AUTH-001: the producer stated `agent_sentence` from typed fields (a
    # domain outcome, not a bug); the report words the failure as that sentence.
    expected: bool = False
    # EXPFAIL-ONCE-001: an expected failure a reported tool result row also
    # states, so the report leaves it to the row. Set only from proof (the
    # sandbox marks the exact exception object its invocation reported).
    stated_by_tool_result: bool = False
    # The typed failure of the model request this Step's decision made, when
    # that request is what failed. None for every other failure.
    model_failure: ModelRequestFailure | None = None
    # The code of the typed operation failure that ended this Step, when its
    # code raised one uncaught (a `SyscallError` code such as
    # `browser_session_crashed`). None for every other failure.
    failure_code: SyscallErrorCode | None = None
    # The class name of the exception the Agent's own code raised uncaught,
    # recorded where the sandbox reports the raise, so a comparison of two
    # failures reads the kind of the raise without the message `developer`
    # carries. None for every failure the Host states without such a raise.
    exception_type: str | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_optional_failure_facts(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        fields = omit_absent_model_failure(handler(self), self.model_failure)
        if self.failure_code is None:
            fields.pop("failure_code", None)
        if self.exception_type is None:
            fields.pop("exception_type", None)
        return fields

    @model_validator(mode="after")
    def _stated_by_a_row_only_when_expected(self) -> StepError:
        if self.stated_by_tool_result and not self.expected:
            raise ValueError(
                "StepError.stated_by_tool_result requires expected: only an "
                "expected failure is stated by a tool result row"
            )
        return self


class StepOutput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: PythonValueRef | HandleResultRef | None
    # Taken in the sandbox as the value was returned, while it was still live.
    value_excerpt: str | None = None
    # Public Run representation produced beside the live value in the sandbox.
    public_projection: PythonValuePublicProjection | None = None


class StepTextOutput(BaseModel):
    """What one Step printed: the display every reader takes, plus the body.

    LARGE-VALUE-001/002 (a-large-durable-value-is-stored-once). Every reader of
    a Step's output takes the same bounded display -- the two Agent paths, the
    Dashboard's history view, and the emptiness test in glance -- so the record
    carries that display inline and the whole body by reference. No existing
    read resolves anything, and the Dashboard stops re-rendering on every
    request what the record can simply hold.

    `body_ref` is present exactly when the display omitted characters, which is
    the same condition `fold_text` truncates under. There is no
    third state where a body was dropped: a Step whose output exceeded the
    display bound has its whole output in the store, and one that did not has
    its whole output in `display`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    display: str = ""
    total_characters: Annotated[int, Field(ge=0)] = 0
    body_ref: PythonValueRef | None = None
    # The content digest of the whole printed text, set by the one constructor
    # of a folded output. A display that omitted nothing is the whole text, so
    # `whole_text_sha256` derives it from the display; absent on a folded
    # record written before this field.
    content_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None

    def whole_text_sha256(self) -> str:
        """The content identity of everything the Step printed.

        A folded record written before `content_sha256` has none; its body
        reference stands in, which no other Step's output shares.
        """

        if self.content_sha256 is not None:
            return self.content_sha256
        if self.body_ref is None:
            return text_sha256(self.display)
        return text_sha256(f"body:{self.body_ref.python_value_id}")

    @model_validator(mode="before")
    @classmethod
    def _accept_a_whole_short_output(cls, value: object) -> object:
        """A bare string is one Step's whole output, and only ever that.

        Not an alias for the model: the coercion carries no `body_ref`, so a
        string longer than the display bound produces a truncated display with
        nothing behind it and `_require_body_exactly_when_omitted` refuses it.
        A long output therefore cannot be built this way at all -- it has to go
        through `build_step_text_output`, which publishes the body. The type
        enforces the invariant rather than a convention asking callers to.
        """

        if isinstance(value, str):
            return {"display": value, "total_characters": len(value)}
        return value

    @property
    def omitted_characters(self) -> int:
        """Derived the way fold_text derives it, not stored twice."""

        return max(0, self.total_characters - OBSERVATION_TEXT_CHAR_LIMIT)

    @model_validator(mode="after")
    def _require_body_exactly_when_omitted(self) -> Self:
        if (self.omitted_characters > 0) != (self.body_ref is not None):
            raise ValueError(
                "StepTextOutput.body_ref: a referenced body belongs to a display "
                "that omitted characters, and to no other; "
                f"total_characters={self.total_characters} "
                f"omitted_characters={self.omitted_characters} "
                f"body_ref={self.body_ref!r}"
            )
        if self.total_characters < len(self.display) and self.body_ref is None:
            raise ValueError(
                "StepTextOutput.total_characters: an untruncated display is the "
                "whole output, so it cannot be longer than the output; "
                f"total_characters={self.total_characters} "
                f"display_characters={len(self.display)}"
            )
        return self


def text_sha256(text: str) -> str:
    """The content digest of one whole text."""

    return sha256(text.encode("utf-8")).hexdigest()


class StepProgress(BaseModel):
    """Whether one NORMAL Step made progress, decided at its exit admission.

    `observation_digest` is what the Step observed; `new_input` and
    `state_changed` are the other two ways a Step makes progress; `streak` is
    how many consecutive Steps of the attempt, this one included, made none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    observation_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    new_input: bool
    state_changed: bool
    streak: Annotated[int, Field(ge=0)]


class StepExecutionFacts(BaseModel):
    """Canonical code boundary and facts produced by one executed Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    canonical_code: str = Field(min_length=1)
    # ParsedAgentCompletion.summary for the completion that produced
    # canonical_code, from the same parse. None means the completion carried
    # no intent line, which parse_agent_completion permits; it is not unknown.
    # Non-empty and may span lines; a one-line surface escapes and bounds it.
    intent_summary: str | None = None
    # ModelCompletion.reasoning_content verbatim, from the same completion
    # canonical_code was parsed from. None means the provider returned none;
    # never re-derived from canonical_code or intent_summary.
    reasoning_content: str | None = None
    # ModelCompletion.reasoning_continuity verbatim, from the same completion
    # canonical_code was parsed from. Present only for a provider validity
    # requirement; never re-derived from any other field.
    reasoning_continuity: ModelReasoningContinuity | None = None
    execution_result: StepOutput | None
    code_history_compaction_result: str | None = None
    text_output: StepTextOutput
    # Wall-clock duration of the Agent code block, measured around the sandbox
    # call before the exit Command is built, so the value is fixed inside that
    # Command and idempotent re-issues carry it unchanged.
    execution_ms: Annotated[float, Field(ge=0.0)]
    assert_executed: bool = False
    tool_calls: tuple[ToolCallRecord, ...] = ()
    # Recorded once, by the committing executor, alongside
    # `namespace_manifest_sha256` on the same commit path (StepTerminal /
    # StepProjection). None when this Step published no generation; that is
    # distinct from a published generation with zero changes for every class.
    namespace_change_counts: StepNamespaceChangeCounts | None = None

    @field_validator("canonical_code")
    @classmethod
    def _require_canonical_code(cls, value: str) -> str:
        if value.strip() == "":
            raise ValueError("StepExecutionRecord.canonical_code must be non-empty")
        return value

    @field_validator("code_history_compaction_result")
    @classmethod
    def _require_non_empty_compaction_result(cls, value: str | None) -> str | None:
        if value is not None and value.strip() == "":
            raise ValueError(
                "StepExecutionRecord.code_history_compaction_result must be non-empty "
                "when present"
            )
        return value


class StepExecutionRecord(StepExecutionFacts):
    runtime_context: RecordedStepRuntimeContext
    # The bounded namespace observation this Step published after execution.
    # It is deliberately separate from AgentPromptSnapshot.namespace_observation,
    # which records the namespace shown to the Provider before this Step ran.
    # None when this Step published no generation.
    namespace_observation: StepNamespaceObservation | None = None

    observation_wires: StepObservationWires | None = None


class StepTerminal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: StepTerminalKind
    output: StepOutput | None
    error: StepError | None
    execution_result: StepOutput | None = None
    failure_origin: StepFailureOrigin | None = None
    interruption: StepInterruptionEvidence | None = None
    namespace_manifest_sha256: NamespaceManifestChecksum | None = None
    # Set at a NORMAL Step's exit admission; None for special Steps, a
    # cancelled Step and records written before the field.
    progress: StepProgress | None = None
    cancellation_reason: CancellationReason | None = None
    cancellation_mode: CancellationMode | None = None
    cancellation_mode_origin: CancellationModeOrigin | None = None
    execution: StepExecutionEvidence | None = None

    @model_validator(mode="after")
    def _validate_payload(self) -> Self:
        if self.kind is StepTerminalKind.COMPLETED:
            if (
                self.output is None
                or self.error is not None
                or self.execution_result is not None
                or self.failure_origin is not None
                or self.interruption is not None
                or self.cancellation_reason is not None
                or self.cancellation_mode is not None
                or self.cancellation_mode_origin is not None
                or self.execution is not None
            ):
                raise ValueError(
                    "StepTerminal: completed requires output and forbids failure facts"
                )
            return self
        if self.kind is StepTerminalKind.CANCELLED:
            if (
                self.output is not None
                or self.error is not None
                or self.execution_result is not None
                or self.failure_origin is not None
                or self.interruption is not None
                or self.namespace_manifest_sha256 is not None
                or self.cancellation_reason is None
                or self.cancellation_mode is None
            ):
                raise ValueError(
                    "StepTerminal: cancelled requires cancellation facts and "
                    "forbids execution and failure facts"
                )
            return self
        if (
            self.error is None
            or self.output is not None
            or self.cancellation_mode_origin is not None
            or (self.kind is not StepTerminalKind.ERROR and self.execution is not None)
        ):
            raise ValueError(
                "StepTerminal: failed or error requires error and forbids output "
                "and cancellation facts"
            )
        if self.kind is StepTerminalKind.ERROR:
            return self
        if self.failure_origin is None:
            raise ValueError("StepTerminal: failed requires failure_origin")
        interruption_expected = (
            self.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        )
        if interruption_expected != (self.interruption is not None):
            raise ValueError(
                "StepTerminal.interruption must be present exactly for "
                "runtime_interrupted failure"
            )
        return self

    @property
    def interrupted_before_code(self) -> bool:
        """Restart recovery settled this Step and none of its code had begun.

        Such a Step did nothing: its input went back to its Run, which
        continues with a fresh Step. Nothing about it is a failure.
        """

        interruption = self.interruption
        return (
            self.kind is StepTerminalKind.FAILED
            and interruption is not None
            and not interruption.execution.code_began
        )


def sorted_handle_types(handle_types: Iterable[str]) -> tuple[str, ...]:
    """A set of Handle type names in the one order every process agrees on."""

    return tuple(sorted(set(handle_types)))


HandleTypeNames = Annotated[tuple[str, ...], AfterValidator(sorted_handle_types)]


@unique
class StepExitKind(StrEnum):
    """How one Step's execution ended, as the exit Command states it.

    The two failure members are not degrees of the same thing. `FAILED` is the
    Agent-correctable terminal: the Task stays alive and takes another Step
    unless the no-progress limit ends it through that Step's own transition.
    `ERROR` is the terminal that ends the Task -- with `task.failed`, or with
    `task.cancelled` when the Task had already entered `CANCELLING` -- so no
    later Step of that Task exists to read it.
    `RecordStepExit._validate_task_message_id` refuses a `StepErroredExit`
    whose transition is not `TaskFailAfterStep`.
    """

    COMPLETED = "completed"
    FAILED = "failed"
    ERROR = "error"
    CANCELLED = "cancelled"


class StepCompletedExit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[StepExitKind.COMPLETED]
    output: StepOutput


class StepFailedExit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[StepExitKind.FAILED]
    error: StepError
    origin: StepFailureOrigin = StepFailureOrigin.LIVE
    interruption: StepInterruptionEvidence | None = None

    @model_validator(mode="after")
    def _validate_interruption(self) -> StepFailedExit:
        interruption_expected = self.origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        if interruption_expected != (self.interruption is not None):
            raise ValueError(
                "StepFailedExit.interruption must be present exactly for "
                "runtime_interrupted origin"
            )
        return self


class StepErroredExit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[StepExitKind.ERROR]
    error: StepError


class StepCancelledExit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[StepExitKind.CANCELLED]
    reason: CancellationReason
    mode: CancellationMode
    mode_origin: CancellationModeOrigin | None = None


StepExit = Annotated[
    StepCompletedExit | StepFailedExit | StepErroredExit | StepCancelledExit,
    Field(discriminator="kind"),
]
