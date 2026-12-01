"""Pure decisions for one-attempt durable provider delivery commands."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, Self

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.kernel.communication.messages import (
    EmailDeliveryTarget,
    ProviderTarget,
    delivery_provider_name,
)
from perdura.kernel.delivery.messages import (
    DeliveryAbandoned,
    DeliveryAttempted,
    DeliveryFailed,
    DeliverySucceeded,
)
from perdura.kernel.delivery.models import (
    CircuitBreakerPhase,
    CircuitBreakerRecord,
    DeliveryAbandonReason,
    DeliveryError,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
    ProviderReceipt,
)
from perdura.kernel.delivery.reducer import DeliveryTransitionError
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    DeliveryId,
    MessageId,
    OccurredAt,
    ScheduleId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

START_ATTEMPT = CommandName("delivery.start_attempt")
RECORD_OUTCOME = CommandName("delivery.record_outcome")
FIRE_RETRY = CommandName("delivery.fire_retry")


@unique
class DeliveryOutcomeKind(StrEnum):
    ACKNOWLEDGED = "acknowledged"
    FAILED = "failed"


class AcknowledgedDeliveryOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[DeliveryOutcomeKind.ACKNOWLEDGED] = DeliveryOutcomeKind.ACKNOWLEDGED
    receipt: ProviderReceipt


class FailedDeliveryOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[DeliveryOutcomeKind.FAILED] = DeliveryOutcomeKind.FAILED
    error: DeliveryError
    retry_after_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = (
        None
    )


DeliveryOutcome = Annotated[
    AcknowledgedDeliveryOutcome | FailedDeliveryOutcome,
    Field(discriminator="kind"),
]


class StartDeliveryAttempt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    attempt: AttemptOrdinal
    message_id: MessageId
    occurred_at: OccurredAt


class RecordDeliveryOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    attempt: AttemptOrdinal
    outcome: DeliveryOutcome
    port_supports_idempotency: bool
    outcome_message_id: MessageId
    companion_message_id: MessageId | None
    retry_schedule_id: ScheduleId | None
    occurred_at: OccurredAt

    @model_validator(mode="after")
    def _validate_message_seeds(self) -> Self:
        if isinstance(self.outcome, AcknowledgedDeliveryOutcome):
            if self.retry_schedule_id is not None:
                raise ValueError(
                    "RecordDeliveryOutcome: acknowledged outcome does not register "
                    "a retry schedule"
                )
            return self
        if self.companion_message_id is None:
            raise ValueError(
                "RecordDeliveryOutcome: failed outcome requires one companion "
                "MessageId for schedule registration or abandonment"
            )
        return self


class FireDeliveryRetry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    attempt: AttemptOrdinal
    schedule_id: ScheduleId
    fired_at: OccurredAt
    schedule_fired_message_id: MessageId
    attempted_message_id: MessageId


class DeliveryRetryRegistrationIntent(BaseModel):
    """Closed scheduling request later materialized in the owning Job batch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    next_attempt: AttemptOrdinal
    delay_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)]


class DeliveryOutcomeDecision(BaseModel):
    """One complete outcome batch without importing schedule implementation types."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    succeeded: DeliverySucceeded | None = None
    failed: DeliveryFailed | None = None
    abandoned: DeliveryAbandoned | None = None
    retry_registration: DeliveryRetryRegistrationIntent | None = None

    @model_validator(mode="after")
    def _validate_closed_batch(self) -> Self:
        if self.succeeded is not None:
            if (
                self.failed is not None
                or self.abandoned is not None
                or self.retry_registration is not None
            ):
                raise ValueError(
                    "DeliveryOutcomeDecision: success must be the sole delivery outcome"
                )
            return self
        if self.failed is None:
            raise ValueError(
                "DeliveryOutcomeDecision: expected success or failed outcome"
            )
        terminal = self.abandoned is not None
        retrying = self.retry_registration is not None
        if terminal == retrying:
            raise ValueError(
                "DeliveryOutcomeDecision: failure requires exactly one of retry or "
                "abandonment"
            )
        return self


class DeliveryRetryFireDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    attempted: DeliveryAttempted


def derive_attempt_command_id(
    delivery_id: DeliveryId,
    attempt: AttemptOrdinal,
) -> CommandId:
    """Derive the one stable command identity for a delivery attempt ordinal."""

    digest = derive_intent_digest("delivery-attempt", str(delivery_id), str(attempt))
    return CommandId(digest)


def decide_start_attempt(
    command: StartDeliveryAttempt,
    state: DeliveryState,
    policy: DeliveryPolicy,
) -> DeliveryAttempted:
    record = state.require(command.delivery_id)
    if record.phase is not DeliveryPhase.PENDING:
        raise DeliveryTransitionError(
            "decide_start_attempt: delivery must be pending with no active attempt; "
            f"delivery_id={command.delivery_id!r} phase={record.phase.value!r}"
        )
    if command.attempt != 1:
        raise DeliveryTransitionError(
            "decide_start_attempt: initial attempt must have ordinal one; "
            f"delivery_id={command.delivery_id!r} attempt={command.attempt!r}"
        )
    return DeliveryAttempted(
        delivery_id=command.delivery_id,
        attempt=command.attempt,
        circuit_breaker=_decide_breaker_attempt(
            state,
            record,
            command.occurred_at,
            policy,
        ),
    )


def decide_record_outcome(
    command: RecordDeliveryOutcome,
    state: DeliveryState,
    policy: DeliveryPolicy,
) -> DeliveryOutcomeDecision:
    record = state.require(command.delivery_id)
    if (
        record.phase is not DeliveryPhase.ATTEMPTING
        or record.active_attempt is None
        or record.active_attempt != command.attempt
    ):
        raise DeliveryTransitionError(
            "decide_record_outcome: expected matching active attempt; "
            f"delivery_id={command.delivery_id!r} phase={record.phase.value!r} "
            f"active_attempt={record.active_attempt!r} outcome_attempt={command.attempt!r}"
        )
    if isinstance(command.outcome, AcknowledgedDeliveryOutcome):
        return DeliveryOutcomeDecision(
            succeeded=DeliverySucceeded(
                delivery_id=command.delivery_id,
                message_id=record.message_id,
                provider_receipt=command.outcome.receipt,
                circuit_breaker=_closed_breaker(record),
                subject=_delivery_subject(record.provider_target),
            )
        )
    circuit_breaker = _decide_breaker_failure(
        state,
        record,
        command.outcome.error,
        command.occurred_at,
        policy,
    )
    failed = DeliveryFailed(
        delivery_id=command.delivery_id,
        error=command.outcome.error,
        circuit_breaker=circuit_breaker,
    )
    error = command.outcome.error
    may_resend = error.may_resend(
        port_supports_idempotency=command.port_supports_idempotency
    )
    delay = policy.retry_delay_after(command.attempt)
    if may_resend and delay is not None:
        provider_delay = command.outcome.retry_after_seconds
        bounded_delay = (
            max(delay, provider_delay) if provider_delay is not None else delay
        )
        retry_delay = (
            max(bounded_delay, policy.breaker_open_seconds)
            if circuit_breaker.phase is CircuitBreakerPhase.OPEN
            else bounded_delay
        )
        return DeliveryOutcomeDecision(
            failed=failed,
            retry_registration=DeliveryRetryRegistrationIntent(
                delivery_id=command.delivery_id,
                next_attempt=AttemptOrdinal(command.attempt + 1),
                delay_seconds=retry_delay,
            ),
        )
    if not error.retryable:
        reason = DeliveryAbandonReason.TERMINAL_FAILURE
    elif may_resend:
        reason = DeliveryAbandonReason.EXHAUSTED
    else:
        reason = DeliveryAbandonReason.OUTCOME_UNKNOWN
    return DeliveryOutcomeDecision(
        failed=failed,
        abandoned=DeliveryAbandoned(
            delivery_id=command.delivery_id,
            message_id=record.message_id,
            reason=reason,
            error=error,
            subject=_delivery_subject(record.provider_target),
        ),
    )


def _delivery_subject(target: ProviderTarget) -> str | None:
    """The best identifying text this aggregate has for what was being sent.

    MBX-013: the delivery
    command layer never holds the original communication Message body (see
    ``DeliveryAbandoned``'s docstring), so a real content excerpt is not
    reachable here. ``EmailDeliveryTarget`` already carries a real
    ``subject`` field on the delivery's own record; ``ImDeliveryTarget``
    carries no content-identifying field at all, so ``None`` is the honest
    answer for it rather than a fabricated title.
    """

    if isinstance(target, EmailDeliveryTarget):
        return target.subject
    return None


def decide_fire_retry(
    command: FireDeliveryRetry,
    state: DeliveryState,
    policy: DeliveryPolicy,
) -> DeliveryRetryFireDecision:
    record = state.require(command.delivery_id)
    if record.phase is not DeliveryPhase.RETRY_WAIT:
        raise DeliveryTransitionError(
            "decide_fire_retry: delivery must await a retry schedule; "
            f"delivery_id={command.delivery_id!r} phase={record.phase.value!r}"
        )
    expected = record.completed_attempts + 1
    if command.attempt != expected:
        raise DeliveryTransitionError(
            "decide_fire_retry: expected next attempt ordinal; "
            f"delivery_id={command.delivery_id!r} expected={expected!r} "
            f"actual={command.attempt!r}"
        )
    return DeliveryRetryFireDecision(
        attempted=DeliveryAttempted(
            delivery_id=command.delivery_id,
            attempt=command.attempt,
            circuit_breaker=_decide_breaker_attempt(
                state,
                record,
                command.fired_at,
                policy,
            ),
        )
    )


def breaker_allows_attempt(
    state: DeliveryState,
    record: DeliveryRecord,
    occurred_at: OccurredAt,
    policy: DeliveryPolicy,
) -> bool:
    provider = delivery_provider_name(record.provider_target)
    breaker = state.circuit_breaker(provider)
    if breaker.phase is CircuitBreakerPhase.CLOSED:
        return True
    if breaker.phase is CircuitBreakerPhase.HALF_OPEN:
        return False
    if breaker.opened_at is None:
        raise ValueError(
            "breaker_allows_attempt: open breaker requires opened_at; "
            f"provider={provider!r}"
        )
    return occurred_at >= OccurredAt(breaker.opened_at + policy.breaker_open_seconds)


def _decide_breaker_attempt(
    state: DeliveryState,
    record: DeliveryRecord,
    occurred_at: OccurredAt,
    policy: DeliveryPolicy,
) -> CircuitBreakerRecord:
    if not breaker_allows_attempt(state, record, occurred_at, policy):
        provider = delivery_provider_name(record.provider_target)
        breaker = state.circuit_breaker(provider)
        raise DeliveryTransitionError(
            "delivery circuit breaker rejects attempt; "
            f"provider={provider!r} phase={breaker.phase.value!r} "
            f"occurred_at={occurred_at!r}"
        )
    provider = delivery_provider_name(record.provider_target)
    breaker = state.circuit_breaker(provider)
    if breaker.phase is CircuitBreakerPhase.CLOSED:
        return breaker
    return breaker.model_copy(
        update={
            "phase": CircuitBreakerPhase.HALF_OPEN,
            "probe_delivery_id": record.delivery_id,
        }
    )


def _closed_breaker(
    record: DeliveryRecord,
) -> CircuitBreakerRecord:
    provider = delivery_provider_name(record.provider_target)
    return CircuitBreakerRecord(provider=provider)


def _decide_breaker_failure(
    state: DeliveryState,
    record: DeliveryRecord,
    error: DeliveryError,
    occurred_at: OccurredAt,
    policy: DeliveryPolicy,
) -> CircuitBreakerRecord:
    provider = delivery_provider_name(record.provider_target)
    breaker = state.circuit_breaker(provider)
    if not error.retryable:
        if breaker.phase is CircuitBreakerPhase.HALF_OPEN:
            return CircuitBreakerRecord(provider=provider)
        return breaker
    failure_count = breaker.consecutive_failures + 1
    should_open = (
        breaker.phase is CircuitBreakerPhase.HALF_OPEN
        or failure_count >= policy.breaker_failure_threshold
    )
    if not should_open:
        return breaker.model_copy(update={"consecutive_failures": failure_count})
    return CircuitBreakerRecord(
        provider=provider,
        phase=CircuitBreakerPhase.OPEN,
        consecutive_failures=failure_count,
        opened_at=occurred_at,
    )


__all__ = [
    "FIRE_RETRY",
    "RECORD_OUTCOME",
    "START_ATTEMPT",
    "AcknowledgedDeliveryOutcome",
    "DeliveryOutcome",
    "DeliveryOutcomeDecision",
    "DeliveryOutcomeKind",
    "DeliveryRetryFireDecision",
    "DeliveryRetryRegistrationIntent",
    "FailedDeliveryOutcome",
    "FireDeliveryRetry",
    "RecordDeliveryOutcome",
    "StartDeliveryAttempt",
    "breaker_allows_attempt",
    "decide_fire_retry",
    "decide_record_outcome",
    "decide_start_attempt",
    "derive_attempt_command_id",
]
