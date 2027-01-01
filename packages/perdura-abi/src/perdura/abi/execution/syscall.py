"""Closed immutable contracts for Job-owned external-effect operations."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum, unique
from typing import Annotated, Literal, NewType, Self

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.source_version import BASED_ON_LIMIT, SourceVersion
from perdura.abi.notice.message import (
    ExternalProtocolData,
    MessageAuthority,
    require_record_authority,
)
from perdura.abi.plugin.provider_usage import ProviderAttempt, UsageMetrics
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.results import KernelError
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RequestId,
    RunId,
    StepId,
)
from perdura.primitive.text_redaction import redact_exact_json, redact_exact_text
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

SyscallName = NewType(
    "SyscallName",
    Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)],
)
SyscallErrorCode = NewType(
    "SyscallErrorCode",
    Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)],
)
# The code a call settles on when a source it rests on changed before it
# committed. The call did not run.
STALE_SOURCE = SyscallErrorCode("stale_source")


@unique
class SyscallErrorCategory(StrEnum):
    VALIDATION = "validation"
    POLICY = "policy"
    TIMEOUT = "timeout"
    EXTERNAL = "external"
    INTERNAL = "internal"


@unique
class OperationPhase(StrEnum):
    """Where one operation stands in its durable lifecycle.

    A phase says nothing about how the operation ended; ``OperationOutcome``
    answers that and is absent until ``SETTLED``. ``REQUEST_COMMITTED`` also
    means no effect was dispatched, and ``EXECUTING`` means one may have run.
    """

    REQUEST_COMMITTED = "request_committed"
    EXECUTING = "executing"
    SETTLED = "settled"


@unique
class OperationOutcome(StrEnum):
    """The closed set of ways one operation can end.

    Single vocabulary for every surface that names an ending: the durable
    ledger record, the recorded wire union an Agent reads back, the readiness
    fact a parked Handle owner resumes on, and the terminal Command that
    commits it. An ending names what ended the operation. Whether a retry can
    duplicate its effect is ``OperationOutcomeCertainty``: work that ran until
    its limit, or until it was cancelled, may have applied a part of it.
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    OUTCOME_UNKNOWN = "outcome_unknown"


@unique
class OperationOriginKind(StrEnum):
    STEP = "step"
    CODE = "code"
    CODE_RUN = "code_run"
    APP_PORT = "app_port"
    MESSAGE = "message"
    HOST = "host"


class StepOperationOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOriginKind.STEP] = OperationOriginKind.STEP
    step_id: StepId


class CodeOperationOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOriginKind.CODE] = OperationOriginKind.CODE
    code_operation_id: OperationId


class CodeRunOperationOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOriginKind.CODE_RUN] = OperationOriginKind.CODE_RUN
    claim_message_id: MessageId


class AppPortOperationOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOriginKind.APP_PORT] = OperationOriginKind.APP_PORT
    context_id: ContextId
    declaring_context_id: ContextId
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    activation_message_id: MessageId
    port_name: str = Field(min_length=1)
    call_id: RequestId


class MessageOperationOrigin(BaseModel):
    """An outbound send: it belongs to the Message it carries, not to a call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOriginKind.MESSAGE] = OperationOriginKind.MESSAGE
    message_id: MessageId


class HostOperationOrigin(BaseModel):
    """Work a person asked of the Host itself, from no code and no App."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOriginKind.HOST] = OperationOriginKind.HOST


OperationOrigin = Annotated[
    StepOperationOrigin
    | CodeOperationOrigin
    | CodeRunOperationOrigin
    | AppPortOperationOrigin
    | MessageOperationOrigin
    | HostOperationOrigin,
    Field(discriminator="kind"),
]


def validate_operation_run_owner(origin: OperationOrigin, run_id: RunId | None) -> None:
    """Validate the intrinsic owner shape; canonical parent facts prove Code ancestry."""
    if isinstance(origin, StepOperationOrigin) and run_id is None:
        raise ValueError("Step operation requires its exact Run owner")
    if (
        not isinstance(origin, StepOperationOrigin | CodeOperationOrigin)
        and run_id is not None
    ):
        raise ValueError("A Context-owned operation cannot claim a Run owner")


@unique
class OperationOutcomeCertainty(StrEnum):
    """What the durable operation facts establish about execution.

    What a reader needs in order to decide whether repeating the operation is
    safe. It is derived from the record of the operation, never stored there: a
    copy could only agree or be wrong. ``RUNNING`` is work under a Handle, which
    goes on without the code that started it and records its own end.
    ``MAY_HAVE_RUN`` is every other operation that started and has no terminal
    result.
    """

    NOT_STARTED = "not_started"
    RUNNING = "running"
    MAY_HAVE_RUN = "may_have_run"
    TERMINAL_RESULT = "terminal_result"


def operation_outcome_certainty(
    phase: OperationPhase,
    outcome: OperationOutcome | None,
    *,
    started: bool,
) -> OperationOutcomeCertainty:
    """Derive execution certainty without persisting a duplicate fact.

    ``started`` is the recorded start: the name of an ending does not say
    whether the operation ran before it.
    """

    if outcome in {OperationOutcome.SUCCEEDED, OperationOutcome.FAILED}:
        return OperationOutcomeCertainty.TERMINAL_RESULT
    if (
        started
        or phase is OperationPhase.EXECUTING
        or outcome is OperationOutcome.OUTCOME_UNKNOWN
    ):
        return OperationOutcomeCertainty.MAY_HAVE_RUN
    return OperationOutcomeCertainty.NOT_STARTED


class SyscallRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SyscallName
    tool_name: str | None = None
    # Which Tool invocation raised this syscall. Populated from the
    # same `current_tool()` observation as `tool_name`, at the same moment; both
    # are None for a syscall raised outside any Tool scope.
    invocation_key: str | None = None
    parent_invocation_key: str | None = Field(
        default=None, exclude_if=lambda key: key is None
    )
    source_line: int | None = Field(
        default=None, gt=0, exclude_if=lambda line: line is None
    )
    # The declared effect of the Tool scope that raised this syscall, from the
    # same observation; None when no Tool effect is attributed to the request.
    # A settled MUTATE Operation is a state change (kernel/run/no_progress.py).
    tool_effect: ToolEffect | None = None
    arguments: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="syscall.request.arguments"),
    ]
    result_authority: MessageAuthority
    """The standing its raising callable declared for what it returns, captured
    when the call was dispatched; ``RUNTIME`` when no registered callable raised
    it. Every visible record of this Operation resolves to it."""
    # What the call rests on: paths, URLs and object ids. The Host compares
    # each one's version before the effect commits.
    based_on: tuple[str, ...] = Field(
        default=(), max_length=BASED_ON_LIMIT, exclude_if=lambda value: not value
    )

    @field_validator("result_authority")
    @classmethod
    def _validate_result_authority(cls, value: MessageAuthority) -> MessageAuthority:
        return require_record_authority(value)

    @field_validator("tool_name")
    @classmethod
    def _normalize_tool_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if normalized == "":
            raise ValueError(
                "SyscallRequest.tool_name: expected non-empty text when present"
            )
        return normalized

    @field_validator("invocation_key")
    @classmethod
    def _normalize_invocation_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if normalized == "":
            raise ValueError(
                "SyscallRequest.invocation_key: expected non-empty text when present"
            )
        return normalized


class SyscallResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="syscall.result.value"),
    ]
    # The Messages this syscall committed, in commit order, stated by the
    # executor that posted them rather than parsed back out of `value`, whose
    # keys vary by syscall and whose `message_id` sometimes names the user's
    # reply instead. Empty for the syscalls that commit nothing, which is most
    # of them. One syscall may commit several, so this is never narrowed to a
    # single id.
    committed_message_ids: tuple[MessageId, ...] = ()

    @field_validator("committed_message_ids")
    @classmethod
    def _require_unique_committed_message_ids(
        cls, value: tuple[MessageId, ...]
    ) -> tuple[MessageId, ...]:
        if len(value) != len(frozenset(value)):
            raise ValueError(
                "SyscallResult.committed_message_ids: expected unique MessageIds; "
                f"values={value!r}"
            )
        return value


class SyscallError(BaseModel):
    """A syscall's terminal refusal, carried in two layers (MBX-014).

    ``developer`` is what the log record and the Dashboard read: it may carry
    a function prefix, a ``key=value`` context tail and identifiers.
    ``agent_sentence`` is the one plain sentence every Agent-visible path
    reads -- no module path, function name, exception repr or internal
    identifier. Every producer states it where the error is built; one with
    no sentence of its own states a generic one from
    ``perdura.abi.execution.agent_failure``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: SyscallErrorCategory
    code: SyscallErrorCode
    developer: DeveloperDiagnostic
    agent_sentence: str = Field(min_length=1)
    # True only when the producer stated `agent_sentence` from typed fields
    # (`perdura.abi.execution.expected_failure`): the refusal is an outcome of
    # a domain rule, not a bug. A producer that states no sentence is
    # unexpected by construction.
    expected: bool = False
    details: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="syscall.error.details"),
    ]
    # A failed model inference keeps what the provider billed for it: the
    # usage of the call that produced the failure, the calls before it, and
    # whether a provider call produced the failure at all. Every other
    # syscall leaves them at their defaults.
    usage: UsageMetrics | None = None
    prior_attempts: tuple[ProviderAttempt, ...] = ()
    provider_called: bool = False

    @model_validator(mode="after")
    def _usage_needs_a_provider_call(self) -> SyscallError:
        if not self.provider_called and self.usage is not None:
            raise ValueError(
                f"SyscallError.usage requires a provider call; code={self.code!r}"
            )
        return self


def redact_syscall_error(
    error: SyscallError,
    replacements: tuple[tuple[str, str], ...],
) -> SyscallError:
    """Replace registered plaintext values everywhere one error carries text."""

    if not replacements:
        return error
    return error.model_copy(
        update={
            "developer": DeveloperDiagnostic(
                summary=redact_exact_text(error.developer.summary, replacements)
            ),
            "agent_sentence": redact_exact_text(error.agent_sentence, replacements),
            "details": redact_exact_json(error.details, replacements),
        }
    )


class RecordedSyscallSuccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOutcome.SUCCEEDED] = OperationOutcome.SUCCEEDED
    result: SyscallResult


class RecordedSyscallFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOutcome.FAILED] = OperationOutcome.FAILED
    error: SyscallError


class RecordedSyscallTimedOut(BaseModel):
    """The deadline ended the operation; its record says whether it had started."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOutcome.TIMED_OUT] = OperationOutcome.TIMED_OUT
    error: SyscallError


class RecordedSyscallCancelled(BaseModel):
    """A cancel ended the operation; its record says whether it had started."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOutcome.CANCELLED] = OperationOutcome.CANCELLED
    error: SyscallError


class RecordedSyscallOutcomeUnknown(BaseModel):
    """Adapter proof that the effect may have run without a terminal result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOutcome.OUTCOME_UNKNOWN] = OperationOutcome.OUTCOME_UNKNOWN
    error: SyscallError


RecordedSyscallOutcome = Annotated[
    RecordedSyscallSuccess
    | RecordedSyscallFailure
    | RecordedSyscallTimedOut
    | RecordedSyscallCancelled
    | RecordedSyscallOutcomeUnknown,
    Field(discriminator="kind"),
]

OperationResult = RecordedSyscallOutcome | None
"""What a Handle read answers: the recorded ending, or ``None`` while unsettled.

``None`` is the single representation of "no outcome yet" across the ledger
record, the Handle read and every projection, so no surface can invent a second
one.
"""


class StaleSourceDetails(BaseModel):
    """The fields a ``stale_source`` error carries in its details."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: str = Field(min_length=1)
    read: SourceVersion
    current: SourceVersion | None = None


class OperationFailure(KernelError):
    """An operation the Agent asked for ended without a value.

    Each terminal outcome raises its own subclass because they demand different
    Agent decisions: only ``OperationOutcomeUnknown`` leaves the external effect
    possibly applied, so it is the one outcome a retry can duplicate. The
    originating ``SyscallError`` stays reachable so a decision that needs the
    failing subsystem's own vocabulary reads typed fields rather than parsing
    the summary text.
    """

    def __init__(self, error: SyscallError) -> None:
        # The Agent reads this text: the sentence, never the developer summary,
        # which stays on ``self.error`` for a decision that needs it.
        super().__init__(error.agent_sentence)
        self.error = error

    def __reduce__(
        self,
    ) -> tuple[type[OperationFailure], tuple[SyscallError], dict[str, object]]:
        # Exception.args describes its display text, while reconstruction needs
        # the typed error that callers inspect after a namespace restore.
        return type(self), (self.error,), self.__dict__


class OperationFailed(OperationFailure):
    """The operation ran and refused; the external effect did not apply."""


class StaleSource(OperationFailed):
    """A source the call rests on changed, so the call did nothing.

    ``reference`` names the source, ``read`` the version the code relied on
    and ``current`` the version it has now, None when it no longer exists.
    """

    def __init__(self, error: SyscallError) -> None:
        super().__init__(error)
        details = StaleSourceDetails.model_validate(error.details)
        self.reference = details.reference
        self.read = details.read
        self.current = details.current


class OperationCancelled(OperationFailure):
    """The operation was cancelled before it produced a value.

    Its text says so when it had started and may have taken effect.
    """


class OperationTimedOut(OperationFailure, TimeoutError):
    """The operation reached its limit, before its start or while it ran.

    Its text says which: one that ran may have taken effect. It is the standard
    ``TimeoutError`` too, so code that catches a timeout catches it.
    """


class OperationOutcomeUnknown(OperationFailure):
    """The external effect may have applied; no terminal result was recorded."""


_RecordedFailureOutcomeModel = (
    type[RecordedSyscallFailure]
    | type[RecordedSyscallTimedOut]
    | type[RecordedSyscallCancelled]
    | type[RecordedSyscallOutcomeUnknown]
)

OPERATION_FAILURE_BY_OUTCOME: Mapping[
    OperationOutcome,
    tuple[_RecordedFailureOutcomeModel, type[OperationFailure]],
] = {
    OperationOutcome.FAILED: (RecordedSyscallFailure, OperationFailed),
    OperationOutcome.CANCELLED: (RecordedSyscallCancelled, OperationCancelled),
    OperationOutcome.TIMED_OUT: (RecordedSyscallTimedOut, OperationTimedOut),
    OperationOutcome.OUTCOME_UNKNOWN: (
        RecordedSyscallOutcomeUnknown,
        OperationOutcomeUnknown,
    ),
}

if frozenset(OPERATION_FAILURE_BY_OUTCOME) | {OperationOutcome.SUCCEEDED} != frozenset(
    OperationOutcome
):
    raise ValueError(
        "perdura.abi.execution.syscall: OPERATION_FAILURE_BY_OUTCOME must name one "
        "recorded wire member and one Agent-facing exception for every "
        "OperationOutcome that carries an error; "
        f"mapped={sorted(outcome.value for outcome in OPERATION_FAILURE_BY_OUTCOME)!r} "
        f"declared={sorted(outcome.value for outcome in OperationOutcome)!r}"
    )


AGENT_OPERATION_FAILURES: tuple[type[OperationFailure], ...] = (
    OperationFailure,
    StaleSource,
    *sorted(
        frozenset(
            failure_type for _, failure_type in OPERATION_FAILURE_BY_OUTCOME.values()
        ),
        key=lambda failure_type: failure_type.__name__,
    ),
)


def recorded_failure_outcome(
    outcome: OperationOutcome,
    error: SyscallError,
) -> RecordedSyscallOutcome:
    """Project a committed non-success outcome onto its recorded union member.

    The only place the Kernel's ledger fields become the Agent-facing wire
    union, so a recorded ``outcome_unknown`` can never reach an Agent flattened
    into a plain failure.
    """
    entry = OPERATION_FAILURE_BY_OUTCOME.get(outcome)
    if entry is None:
        raise ValueError(
            "perdura.abi.execution.syscall.recorded_failure_outcome: succeeded "
            "operations carry a result rather than an error; "
            f"outcome={outcome.value!r} code={error.code!r}"
        )
    recorded_type, _ = entry
    return recorded_type(error=error)


def recorded_outcome_kind(outcome: RecordedSyscallOutcome) -> OperationOutcome:
    """The ledger outcome of one recorded union member."""

    return next(
        (
            kind
            for kind, (recorded, _) in OPERATION_FAILURE_BY_OUTCOME.items()
            if isinstance(outcome, recorded)
        ),
        OperationOutcome.SUCCEEDED,
    )


def operation_failure(
    outcome: OperationOutcome,
    error: SyscallError,
) -> OperationFailure:
    """Rebuild the Agent-facing exception a terminal failure outcome names."""
    entry = OPERATION_FAILURE_BY_OUTCOME.get(outcome)
    if entry is None:
        raise ValueError(
            "perdura.abi.execution.syscall.operation_failure: outcome carries a "
            f"value rather than a failure; outcome={outcome.value!r} "
            f"code={error.code!r}"
        )
    if outcome is OperationOutcome.FAILED and error.code == STALE_SOURCE:
        return StaleSource(error)
    _, failure_type = entry
    return failure_type(error)


class SandboxSyscallRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    step_id: StepId
    code_run_origin: CodeRunOperationOrigin | None = None
    # None for a CodeRun call that states no timeout of its own: it runs until
    # it ends or the code stops awaiting it.
    deadline_at: OccurredAt | None
    name: SyscallName
    tool_name: str | None = None
    invocation_key: str | None = None
    parent_invocation_key: str | None = Field(
        default=None, exclude_if=lambda key: key is None
    )
    source_line: int | None = Field(
        default=None, gt=0, exclude_if=lambda line: line is None
    )
    tool_effect: ToolEffect | None = None
    arguments: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="sandbox.syscall.request.arguments"),
    ]
    based_on: tuple[str, ...] = Field(default=(), max_length=BASED_ON_LIMIT)
    # The names of a release under which hooks know this call too.
    released_names: tuple[str, ...] = ()

    @field_validator("tool_name", "invocation_key")
    @classmethod
    def _normalize_tool_attribution(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class OperationAuthorizationState(StrEnum):
    """Durable pre-effect authorization, distinct from effect dispatch.

    The operation stays ``REQUEST_COMMITTED`` in both states. ``EXECUTING``
    still means the effect may have started.
    """

    AWAITING = "awaiting"
    GRANTED = "granted"


class OperationAuthorization(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: OperationAuthorizationState
    request_message_ids: tuple[MessageId, ...] = Field(min_length=1)
    goal_epoch: int = Field(ge=0)
    # Only the code that made the call can use what it gives, so the call ends
    # with that code instead of waiting on.
    needs_its_code: bool = Field(default=False, exclude_if=lambda value: not value)


class OperationRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    context_id: ContextId
    run_id: RunId | None
    origin: OperationOrigin
    request: SyscallRequest
    request_message_id: MessageId
    deadline_at: OccurredAt | None
    # Absent on operations that never waited for a person. Optional so records
    # written before this evidence still load.
    authorization: OperationAuthorization | None = None
    # Real wall clocks: the dispatcher stamps each syscall Message at the
    # moment the effect happens, so these are the one durable timing source
    # for an operation. Step lifecycle clocks are derived and cannot serve.
    requested_at: OccurredAt
    phase: OperationPhase
    outcome: OperationOutcome | None = None
    terminal_message_id: MessageId | None = None
    terminal_at: OccurredAt | None = None
    result: SyscallResult | None = None
    error: SyscallError | None = None

    @model_validator(mode="after")
    def _validate_execution_owner(self) -> Self:
        validate_operation_run_owner(self.origin, self.run_id)
        return self

    @model_validator(mode="after")
    def _validate_phase_payload(self) -> Self:
        if self.phase in (
            OperationPhase.REQUEST_COMMITTED,
            OperationPhase.EXECUTING,
        ):
            if (
                self.outcome is not None
                or self.terminal_message_id is not None
                or self.terminal_at is not None
                or self.result is not None
                or self.error is not None
            ):
                raise ValueError(
                    "OperationRecord unsettled phase cannot contain outcome data; "
                    f"operation_id={self.operation_id!r} phase={self.phase.value!r}"
                )
            return self
        if self.outcome is None:
            raise ValueError(
                "OperationRecord settled phase requires an outcome; "
                f"operation_id={self.operation_id!r} phase={self.phase.value!r}"
            )
        if self.terminal_message_id is None:
            raise ValueError(
                "OperationRecord settled phase requires a terminal MessageId; "
                f"operation_id={self.operation_id!r} phase={self.phase.value!r}"
            )
        if self.terminal_at is None:
            raise ValueError(
                "OperationRecord settled phase requires a terminal OccurredAt; "
                f"operation_id={self.operation_id!r} phase={self.phase.value!r}"
            )
        if self.outcome is OperationOutcome.SUCCEEDED:
            if self.result is None or self.error is not None:
                raise ValueError(
                    "OperationRecord succeeded outcome requires only a result; "
                    f"operation_id={self.operation_id!r}"
                )
            return self
        if self.error is None or self.result is not None:
            raise ValueError(
                "OperationRecord non-success outcome requires only an error; "
                f"operation_id={self.operation_id!r} outcome={self.outcome.value!r}"
            )
        return self

    @property
    def terminal_clock(self) -> OccurredAt:
        """The real instant this operation reached its terminal state.

        A settled record always carries one, so readers narrow through this
        rather than each restating the phase invariant.
        """
        if self.terminal_at is None:
            raise ValueError(
                "OperationRecord.terminal_clock read on an unsettled operation; "
                f"operation_id={self.operation_id!r} phase={self.phase.value!r}"
            )
        return self.terminal_at

    @property
    def succeeded_result(self) -> SyscallResult:
        """The result of a succeeded operation."""
        if self.outcome is not OperationOutcome.SUCCEEDED or self.result is None:
            raise ValueError(
                "OperationRecord.succeeded_result read on an operation that did "
                f"not succeed; operation_id={self.operation_id!r} "
                f"phase={self.phase.value!r} outcome={self.outcome!r}"
            )
        return self.result


class SandboxSyscallReply(BaseModel):
    """The host's answer to one sandbox syscall request.

    Carries the operation's outcome verbatim rather than a reply-local
    success/failure flag, so the sandbox raises the same Agent-facing exception
    the durable record would produce on a later Handle read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    outcome: RecordedSyscallOutcome


def operation_status_label(operation: OperationRecord) -> str:
    """The one word every read-only surface shows for where an operation stands.

    A settled operation is described by how it ended; an unsettled one by the
    phase it is still in. Sole authority so two projections cannot disagree.
    """
    if operation.outcome is not None:
        return operation.outcome.value
    return operation.phase.value


def require_run_id(value: RunId) -> RunId:
    if not value.strip():
        raise ValueError("Syscall run_id requires a non-empty RunId")
    return value


__all__ = [
    "AGENT_OPERATION_FAILURES",
    "OPERATION_FAILURE_BY_OUTCOME",
    "STALE_SOURCE",
    "CodeOperationOrigin",
    "CodeRunOperationOrigin",
    "HostOperationOrigin",
    "OperationCancelled",
    "OperationFailed",
    "OperationFailure",
    "OperationOrigin",
    "OperationOriginKind",
    "OperationOutcome",
    "OperationOutcomeCertainty",
    "OperationOutcomeUnknown",
    "OperationPhase",
    "OperationRecord",
    "OperationResult",
    "OperationTimedOut",
    "RecordedSyscallCancelled",
    "RecordedSyscallFailure",
    "RecordedSyscallOutcome",
    "RecordedSyscallOutcomeUnknown",
    "RecordedSyscallSuccess",
    "RecordedSyscallTimedOut",
    "SandboxSyscallReply",
    "SandboxSyscallRequest",
    "StaleSource",
    "StaleSourceDetails",
    "StepOperationOrigin",
    "SyscallError",
    "SyscallErrorCategory",
    "SyscallErrorCode",
    "SyscallName",
    "SyscallRequest",
    "SyscallResult",
    "operation_failure",
    "operation_outcome_certainty",
    "operation_status_label",
    "recorded_failure_outcome",
    "redact_syscall_error",
    "require_run_id",
    "validate_operation_run_owner",
]
