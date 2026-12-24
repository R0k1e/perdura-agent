"""Closed immutable contracts for Job-owned external-effect operations."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum, unique
from typing import Annotated, Generic, Literal, NewType, Self, TypeVar

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.source_version import BASED_ON_LIMIT, SourceVersion
from perdura.abi.notice.message import (
    ExternalProtocolData,
    MessageAuthority,
    admit_unique_members,
    require_record_authority,
)
from perdura.abi.plugin.provider_usage import ProviderAttempt, UsageMetrics
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.results import KernelError
from perdura.primitive.derived_index import DerivedIndex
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
from perdura.primitive.identity_span import IdentitySpan
from perdura.primitive.operation_identity import (
    decision_operation_ids,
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
# The code a call settles on when its authorization wait ends before a decision
# because the Step that made it must end first. The call did not run and its
# card stays pending.
AUTHORIZATION_WAIT_DEFERRED = SyscallErrorCode("authorization_wait_deferred")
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
    commits it. ``OUTCOME_UNKNOWN`` is the only ending that leaves the external
    effect possibly applied, so it is the only one a retry can duplicate.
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


OperationOrigin = Annotated[
    StepOperationOrigin
    | CodeOperationOrigin
    | CodeRunOperationOrigin
    | AppPortOperationOrigin
    | MessageOperationOrigin,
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
    safe. It is reported, never stored: the phase and the outcome already
    determine it, and a stored copy could only agree or be wrong.
    """

    NOT_STARTED = "not_started"
    MAY_HAVE_RUN = "may_have_run"
    TERMINAL_RESULT = "terminal_result"


def operation_outcome_certainty(
    phase: OperationPhase,
    outcome: OperationOutcome | None,
) -> OperationOutcomeCertainty:
    """Derive execution certainty without persisting a duplicate fact."""

    if outcome is None:
        if phase is OperationPhase.REQUEST_COMMITTED:
            return OperationOutcomeCertainty.NOT_STARTED
        return OperationOutcomeCertainty.MAY_HAVE_RUN
    if outcome in {OperationOutcome.SUCCEEDED, OperationOutcome.FAILED}:
        return OperationOutcomeCertainty.TERMINAL_RESULT
    if outcome is OperationOutcome.OUTCOME_UNKNOWN:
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
    """Adapter proof that the deadline expired before any external effect."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[OperationOutcome.TIMED_OUT] = OperationOutcome.TIMED_OUT
    error: SyscallError


class RecordedSyscallCancelled(BaseModel):
    """Adapter proof that cancellation occurred before any external effect."""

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
    """The operation was cancelled before it produced a value."""


class OperationTimedOut(OperationFailure, TimeoutError):
    """The operation reached its limit before it started, so nothing ran.

    It is the standard ``TimeoutError`` too, so code that catches a timeout
    catches it. One stopped while it ran is ``OperationOutcomeUnknown``.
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
    tool_effect: ToolEffect | None = None
    arguments: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="sandbox.syscall.request.arguments"),
    ]
    based_on: tuple[str, ...] = Field(default=(), max_length=BASED_ON_LIMIT)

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


class _OperationIndex:
    """The positions one `OperationState` answers every operation question from.

    Each map holds positions in the state's own tuple rather than records, so a
    settlement -- which replaces one record where it stands and changes no
    position -- carries every map forward by reference, and a new request copies
    a map of positions rather than rebuilding one. Each map is built the first
    time a question of its kind is asked, so a state nobody asks about the Steps
    of never pays for them.
    """

    __slots__ = (
        "_by_id",
        "_invoked",
        "_of_claim",
        "_of_context",
        "_of_run",
        "_operations",
        "_originated",
        "_referring",
        "_submitted",
    )

    def __init__(
        self,
        operations: tuple[OperationRecord, ...],
        *,
        by_id: dict[OperationId, int] | None = None,
        submitted: dict[StepId, tuple[int, ...]] | None = None,
        originated: dict[StepId, tuple[int, ...]] | None = None,
        of_run: dict[RunId, tuple[int, ...]] | None = None,
        of_claim: dict[MessageId, tuple[int, ...]] | None = None,
        of_context: dict[ContextId, tuple[int, ...]] | None = None,
        invoked: dict[tuple[RunId, str], tuple[int, ...]] | None = None,
        referring: dict[str, tuple[int, ...]] | None = None,
    ) -> None:
        self._operations = operations
        self._by_id = by_id
        self._submitted = submitted
        self._originated = originated
        self._of_run = of_run
        self._of_claim = of_claim
        self._of_context = of_context
        self._invoked = invoked
        self._referring = referring

    @property
    def by_id(self) -> dict[OperationId, int]:
        if self._by_id is None:
            self._by_id = {
                operation.operation_id: position
                for position, operation in enumerate(self._operations)
            }
        return self._by_id

    @property
    def submitted(self) -> dict[StepId, tuple[int, ...]]:
        if self._submitted is None:
            grouped: dict[StepId, list[int]] = {}
            for position, operation in enumerate(self._operations):
                origin = operation.origin
                if isinstance(origin, StepOperationOrigin):
                    grouped.setdefault(origin.step_id, []).append(position)
            self._submitted = {
                step_id: tuple(positions) for step_id, positions in grouped.items()
            }
        return self._submitted

    @property
    def originated(self) -> dict[StepId, tuple[int, ...]]:
        if self._originated is None:
            grouped: dict[StepId, list[int]] = {}
            for position, operation in enumerate(self._operations):
                step_id = self.origin_step_id(operation)
                if step_id is not None:
                    grouped.setdefault(step_id, []).append(position)
            self._originated = {
                step_id: tuple(positions) for step_id, positions in grouped.items()
            }
        return self._originated

    @property
    def of_claim(self) -> dict[MessageId, tuple[int, ...]]:
        if self._of_claim is None:
            grouped: dict[MessageId, list[int]] = {}
            for position, operation in enumerate(self._operations):
                origin = operation.origin
                if isinstance(origin, CodeRunOperationOrigin):
                    grouped.setdefault(origin.claim_message_id, []).append(position)
            self._of_claim = {key: tuple(value) for key, value in grouped.items()}
        return self._of_claim

    @property
    def of_context(self) -> dict[ContextId, tuple[int, ...]]:
        if self._of_context is None:
            grouped: dict[ContextId, list[int]] = {}
            for position, operation in enumerate(self._operations):
                grouped.setdefault(operation.context_id, []).append(position)
            self._of_context = {key: tuple(value) for key, value in grouped.items()}
        return self._of_context

    @property
    def of_run(self) -> dict[RunId, tuple[int, ...]]:
        if self._of_run is None:
            grouped: dict[RunId, list[int]] = {}
            for position, operation in enumerate(self._operations):
                if operation.run_id is not None:
                    grouped.setdefault(operation.run_id, []).append(position)
            self._of_run = {
                run_id: tuple(positions) for run_id, positions in grouped.items()
            }
        return self._of_run

    @property
    def invoked(self) -> dict[tuple[RunId, str], tuple[int, ...]]:
        if self._invoked is None:
            grouped: dict[tuple[RunId, str], list[int]] = {}
            for position, operation in enumerate(self._operations):
                key = _invocation_key(operation)
                if key is not None:
                    grouped.setdefault(key, []).append(position)
            self._invoked = {
                key: tuple(positions) for key, positions in grouped.items()
            }
        return self._invoked

    @property
    def referring(self) -> dict[str, tuple[int, ...]]:
        if self._referring is None:
            grouped: dict[str, list[int]] = {}
            for position, operation in enumerate(self._operations):
                key = _referred_operation_key(operation)
                if key is not None:
                    grouped.setdefault(key, []).append(position)
            self._referring = {
                key: tuple(positions) for key, positions in grouped.items()
            }
        return self._referring

    def records(self, positions: tuple[int, ...]) -> tuple[OperationRecord, ...]:
        return tuple(self._operations[position] for position in positions)

    def extended(
        self,
        operations: tuple[OperationRecord, ...],
        records: tuple[OperationRecord, ...],
    ) -> _OperationIndex:
        """The index of the state this one becomes when `records` are appended.

        `operations` ends with `records`, in order. The result equals extending
        by each record in turn. Each built map is copied once per call, and the
        positions the batch adds under one key are joined to that key's
        positions once, so a batch costs its own size plus one copy of each map.
        """

        by_id = dict(self.by_id)
        extended = _OperationIndex(operations, by_id=by_id)
        submitted: dict[StepId, list[int]] = {}
        originated: dict[StepId, list[int]] = {}
        of_run: dict[RunId, list[int]] = {}
        of_claim: dict[MessageId, list[int]] = {}
        of_context: dict[ContextId, list[int]] = {}
        invoked: dict[tuple[RunId, str], list[int]] = {}
        referring: dict[str, list[int]] = {}
        first = len(operations) - len(records)
        for position, record in enumerate(records, start=first):
            if self._originated is not None:
                _arrive(originated, extended.origin_step_id(record), position)
            by_id[record.operation_id] = position
            origin = record.origin
            if isinstance(origin, StepOperationOrigin):
                _arrive(submitted, origin.step_id, position)
            if isinstance(origin, CodeRunOperationOrigin):
                _arrive(of_claim, origin.claim_message_id, position)
            _arrive(of_run, record.run_id, position)
            _arrive(of_context, record.context_id, position)
            _arrive(invoked, _invocation_key(record), position)
            _arrive(referring, _referred_operation_key(record), position)
        extended._submitted = _joined(self._submitted, submitted)
        extended._originated = _joined(self._originated, originated)
        extended._of_run = _joined(self._of_run, of_run)
        extended._of_claim = _joined(self._of_claim, of_claim)
        extended._of_context = _joined(self._of_context, of_context)
        extended._invoked = _joined(self._invoked, invoked)
        extended._referring = _joined(self._referring, referring)
        return extended

    def rebound(
        self,
        operations: tuple[OperationRecord, ...],
        *,
        request_kept: bool,
    ) -> _OperationIndex:
        """The index of the state this one becomes when a record is replaced.

        A replacement keeps the record's identity, origin, Task and position, so
        every map already holds the right positions and only the tuple they read
        through is new. The maps keyed by what a request names are carried only
        when the replacement kept those keys; otherwise they are rebuilt on the
        next question of their kind.
        """

        return _OperationIndex(
            operations,
            by_id=self._by_id,
            submitted=self._submitted,
            originated=self._originated,
            of_run=self._of_run,
            of_claim=self._of_claim,
            of_context=self._of_context,
            invoked=self._invoked if request_kept else None,
            referring=self._referring if request_kept else None,
        )

    def origin_step_id(self, operation: OperationRecord) -> StepId | None:
        """The Step an operation was submitted from, directly or through Code.

        An App port, CodeRun or outbound send has no running Step behind it, which
        is an answer rather than a failure.
        """

        origin = operation.origin
        if isinstance(origin, StepOperationOrigin):
            return origin.step_id
        if isinstance(
            origin,
            AppPortOperationOrigin | CodeRunOperationOrigin | MessageOperationOrigin,
        ):
            return None
        if not isinstance(origin, CodeOperationOrigin):
            raise TypeError(
                "OperationState index: unregistered operation origin; "
                f"origin_type={type(origin).__qualname__!r}"
            )
        parent_position = self.by_id.get(origin.code_operation_id)
        if parent_position is None:
            raise LookupError(
                "OperationState index: Code Operation parent is not recorded; "
                f"operation_id={operation.operation_id!r} "
                f"parent_operation_id={origin.code_operation_id!r}"
            )
        parent = self._operations[parent_position]
        if not isinstance(parent.origin, StepOperationOrigin):
            raise ValueError(
                "OperationState index: a Code Operation parent must originate "
                "from a Task Step; "
                f"operation_id={operation.operation_id!r} "
                f"parent_operation_id={parent.operation_id!r} "
                f"parent_origin={parent.origin!r}"
            )
        return parent.origin.step_id


# One index per live state instance (`DerivedIndex`): derived from `operations`
# alone, and carried forward by `append` and `replace`.
_OPERATION_INDEXES: DerivedIndex[OperationState, _OperationIndex] = DerivedIndex()


def _remember_index(state: OperationState, index: _OperationIndex) -> _OperationIndex:
    return _OPERATION_INDEXES.remember(state, index)


def _indexes_alike(validated: OperationRecord, built: OperationRecord) -> bool:
    """Whether validation kept every value the operation index is keyed by."""

    return (
        validated.operation_id == built.operation_id
        and validated.context_id == built.context_id
        and validated.run_id == built.run_id
        and validated.origin == built.origin
        and _invocation_key(validated) == _invocation_key(built)
        and _referred_operation_key(validated) == _referred_operation_key(built)
    )


def _invocation_key(operation: OperationRecord) -> tuple[RunId, str] | None:
    """The Tool invocation one operation was raised by, keyed by its Task."""

    invocation_key = operation.request.invocation_key
    if invocation_key is None or operation.run_id is None:
        return None
    return operation.run_id, invocation_key


def _referred_operation_key(operation: OperationRecord) -> str | None:
    """The operation one request names within its owning Context.

    A request that acts on another operation -- reading its result, waiting
    on it -- names it as `arguments.operation_id`.
    """

    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    referred = arguments.get("operation_id")
    if not isinstance(referred, str):
        return None
    return referred


def _arrive[K](arrivals: dict[K, list[int]], key: K | None, position: int) -> None:
    if key is not None:
        arrivals.setdefault(key, []).append(position)


def _joined[K](
    grouped: dict[K, tuple[int, ...]] | None,
    arrivals: dict[K, list[int]],
) -> dict[K, tuple[int, ...]] | None:
    """`grouped` with each key's arriving positions after its own, or None."""

    if grouped is None:
        return None
    joined = dict(grouped)
    for key, positions in arrivals.items():
        joined[key] = (*joined.get(key, ()), *positions)
    return joined


def _index_of(state: OperationState) -> _OperationIndex:
    return _OPERATION_INDEXES.of(state, lambda: _OperationIndex(state.operations))


Record = TypeVar(
    "Record", bound=OperationRecord, default=OperationRecord, covariant=True
)


class OperationState(BaseModel, Generic[Record]):
    """Every recorded operation of one Job, in the order it was requested.

    The tuple order is the order the requests committed, and it is the order
    the records are stored in, so a settlement replaces its record where it
    already stands and a new request is appended after the last one. An
    `OperationId` is a content digest, so ordering by it would be an order
    nothing means and would move every later record whenever one was added;
    a history-growing partition appends and never shifts existing ordinals.

    It is also the sole authority for every question about that history: the
    operation with an id, the operations one Step submitted, the operations one
    Step originated, the operations of one Task, and the decision one Step
    asked for. Each answer comes from one derived index rather than from a walk
    over the tuple, so a caller that needs another relation over operations
    extends the index here instead of scanning its own copy.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operations: tuple[Record, ...] = ()

    @field_validator("operations")
    @classmethod
    def _require_unique_operations(
        cls, value: tuple[Record, ...]
    ) -> tuple[Record, ...]:
        ids = tuple(operation.operation_id for operation in value)
        if len(ids) != len(frozenset(ids)):
            raise ValueError("OperationState requires unique OperationIds")
        return value

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> Self | None:
        """Install one change after deciding uniqueness over what it changed.

        The installed state keeps the index the command's own append or
        replace built, rebound to the validated records, so no later read
        rebuilds it.
        """

        admitted = admit_unique_members(
            cls,
            previous=previous,
            fields=fields,
            spans=spans,
            field="operations",
            members=lambda state: state.operations,
            key=lambda record: record.operation_id,
            refusal="OperationState requires unique OperationIds",
            held_keys=lambda state: _index_of(state).by_id,
        )
        if admitted is None or not isinstance(candidate, OperationState):
            return admitted
        span = spans["operations"]
        operations = admitted.operations
        built = candidate.operations
        if all(
            _indexes_alike(operations[position], built[position])
            for position in range(span.start, span.resulting_stop)
        ):
            _remember_index(
                admitted,
                _index_of(candidate).rebound(operations, request_kept=True),
            )
        return admitted

    def prepare_index(self) -> None:
        """Index recovered Operations before the first command."""
        index = _index_of(self)
        _ = (
            index.by_id,
            index.submitted,
            index.originated,
            index.of_run,
            index.of_context,
            index.invoked,
            index.referring,
        )

    def get(self, operation_id: OperationId) -> OperationRecord | None:
        index = _index_of(self)
        position = index.by_id.get(operation_id)
        return None if position is None else self.operations[position]

    def require(self, operation_id: OperationId) -> OperationRecord:
        operation = self.get(operation_id)
        if operation is None:
            raise LookupError(
                "OperationState.require: no requested operation; "
                f"operation_id={operation_id!r}"
            )
        return operation

    def of_code_run(self, claim_id: MessageId) -> tuple[OperationRecord, ...]:
        """Recorded operations from this exact CodeRun claim."""
        index = _index_of(self)
        return index.records(index.of_claim.get(claim_id, ()))

    def recent_of_code_run(
        self, claim_id: MessageId, *, limit: int
    ) -> tuple[OperationRecord, ...]:
        """Return the latest recorded operations from this exact CodeRun claim."""
        if limit <= 0:
            raise ValueError("Recent operation limit must be positive")
        index = _index_of(self)
        return index.records(index.of_claim.get(claim_id, ())[-limit:])

    def submitted_by_step(self, step_id: StepId) -> tuple[OperationRecord, ...]:
        """Every operation this Step submitted itself, in recorded order."""

        index = _index_of(self)
        return index.records(index.submitted.get(step_id, ()))

    def originated_by_step(self, step_id: StepId) -> tuple[OperationRecord, ...]:
        """Every operation this Step caused, in recorded order.

        Wider than `submitted_by_step`: a Handle the Step's code drives submits
        its own operations, which name the Code operation they came from rather
        than the Step, and they belong to the Step that opened it. An operation
        an event dispatched belongs to no Step.
        """

        index = _index_of(self)
        return index.records(index.originated.get(step_id, ()))

    def position(self, operation_id: OperationId) -> int:
        """Where one recorded operation stands in the request order."""

        return _index_of(self).by_id[operation_id]

    def originated_positions(self, step_id: StepId) -> tuple[int, ...]:
        """The request-order positions of the operations this Step caused."""

        return _index_of(self).originated.get(step_id, ())

    def origin_step_id(self, operation: OperationRecord) -> StepId | None:
        """The Step one recorded operation was originated by, if any.

        The same relation `originated_by_step` groups, asked about one record by
        a reader that already holds it.
        """

        return _index_of(self).origin_step_id(operation)

    def of_context(self, context_id: ContextId) -> tuple[OperationRecord, ...]:
        """Every operation of the owning Context, in recorded order."""
        index = _index_of(self)
        return index.records(index.of_context.get(context_id, ()))

    def of_run(self, run_id: RunId) -> tuple[OperationRecord, ...]:
        """Every operation recorded for one Task, in recorded order."""

        index = _index_of(self)
        return index.records(index.of_run.get(run_id, ()))

    def invoked_by(
        self,
        run_id: RunId,
        invocation_key: str,
    ) -> tuple[OperationRecord, ...]:
        """Every operation one Tool invocation of one Task raised, in order."""

        index = _index_of(self)
        return index.records(index.invoked.get((run_id, invocation_key), ()))

    def referring_to(
        self,
        operation_id: str,
    ) -> tuple[OperationRecord, ...]:
        """Every operation of this Context whose request names another, in order.

        A request that acts on another operation names it as
        `arguments.operation_id`: reading its result is one.
        """

        index = _index_of(self)
        return index.records(index.referring.get(operation_id, ()))

    def decision_of(self, step_id: StepId) -> OperationRecord | None:
        """The inference this Step asked for, or None when it asked for none.

        A Step's decision operation carries the id derived from the Step and the
        decision ordinal, and the syscall request reducer refuses any other
        `model.infer` for a Step, so this lookup is the whole answer.
        """

        return next(
            (
                decision
                for identity in decision_operation_ids(str(step_id))
                if (decision := self.get(OperationId(identity))) is not None
            ),
            None,
        )

    def append(self, record: OperationRecord) -> Self:
        """This state with one newly requested operation recorded last.

        The record is already a validated `OperationRecord`, and the one
        container invariant its arrival can break -- a duplicate id -- is
        decided here against the index, so appending costs what the append
        changed rather than one validation pass over the whole history.
        """

        return self.append_many((record,))

    def append_many(self, records: Iterable[OperationRecord]) -> Self:
        """This state with newly requested operations recorded last, in order.

        Equal to appending each record in turn, and refused at the same record
        with the same error. The history and each built index map are copied
        once for the whole batch rather than once per record.
        """

        arriving = tuple(records)
        if not arriving:
            return self
        index = _index_of(self)
        recorded = index.by_id
        batch: set[OperationId] = set()
        for record in arriving:
            if record.operation_id in recorded or record.operation_id in batch:
                raise ValueError(
                    "OperationState.append: OperationId is already recorded; "
                    f"operation_id={record.operation_id!r}"
                )
            batch.add(record.operation_id)
        operations = (*self.operations, *arriving)
        appended = type(self).model_construct(operations=operations)
        _remember_index(appended, index.extended(operations, arriving))
        return appended

    def replace(self, record: OperationRecord) -> Self:
        """This state with one recorded operation replaced where it stands."""

        index = _index_of(self)
        position = index.by_id.get(record.operation_id)
        if position is None:
            raise ValueError(
                "OperationState.replace: no recorded operation to replace; "
                f"operation_id={record.operation_id!r}"
            )
        operations = (
            *self.operations[:position],
            record,
            *self.operations[position + 1 :],
        )
        replaced = type(self).model_construct(operations=operations)
        held = self.operations[position]
        _remember_index(
            replaced,
            index.rebound(
                operations,
                request_kept=_invocation_key(held) == _invocation_key(record)
                and _referred_operation_key(held) == _referred_operation_key(record),
            ),
        )
        return replaced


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
    "AUTHORIZATION_WAIT_DEFERRED",
    "OPERATION_FAILURE_BY_OUTCOME",
    "STALE_SOURCE",
    "CodeOperationOrigin",
    "CodeRunOperationOrigin",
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
    "OperationState",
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
