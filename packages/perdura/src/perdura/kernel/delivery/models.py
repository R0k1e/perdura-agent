"""Immutable state and values for durable provider delivery obligations."""

from __future__ import annotations

from bisect import bisect_left
from enum import StrEnum, unique
from functools import cached_property
from typing import Annotated, Self

from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.kernel.communication.messages import ProviderTarget
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.primitive.identities import (
    ChannelId,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

_NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_PositiveFiniteSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]
_NonNegativeFiniteSeconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


@unique
class DeliveryPhase(StrEnum):
    PENDING = "pending"
    ATTEMPTING = "attempting"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    ABANDONED = "abandoned"


_RETRYABLE_ERROR_CATEGORIES = frozenset(
    {
        DeliveryErrorCategory.TIMEOUT,
        DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
        DeliveryErrorCategory.RATE_LIMITED,
    }
)


@unique
class DeliveryAbandonReason(StrEnum):
    TERMINAL_FAILURE = "terminal_failure"
    EXHAUSTED = "exhausted"
    OUTCOME_UNKNOWN = "outcome_unknown"


@unique
class CircuitBreakerPhase(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerRecord(BaseModel):
    """Materialized health state for one provider delivery boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: _NonEmptyText
    phase: CircuitBreakerPhase = CircuitBreakerPhase.CLOSED
    consecutive_failures: Annotated[int, Field(ge=0)] = 0
    opened_at: OccurredAt | None = Field(default=None, allow_inf_nan=False)
    probe_delivery_id: DeliveryId | None = None

    @model_validator(mode="after")
    def _validate_phase_evidence(self) -> Self:
        if self.phase is CircuitBreakerPhase.CLOSED:
            if self.opened_at is not None or self.probe_delivery_id is not None:
                raise ValueError("closed circuit breaker cannot contain open evidence")
            return self
        if self.opened_at is None:
            raise ValueError("open circuit breaker requires opened_at")
        if self.phase is CircuitBreakerPhase.OPEN:
            if self.probe_delivery_id is not None:
                raise ValueError("open circuit breaker cannot contain an active probe")
            return self
        if self.probe_delivery_id is None:
            raise ValueError("half-open circuit breaker requires one active probe")
        return self


class DeliveryError(BaseModel):
    """One failed attempt, as stated by the site that saw it fail.

    ``possibly_delivered`` is true when the request may already have reached
    the provider: only the producer knows how far the send got. An error
    recorded before the field existed decodes as not delivered, the meaning
    its retry was decided under.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: DeliveryErrorCategory
    detail: _NonEmptyText
    possibly_delivered: bool = False

    @property
    def retryable(self) -> bool:
        return self.category in _RETRYABLE_ERROR_CATEGORIES

    def may_resend(self, *, port_supports_idempotency: bool) -> bool:
        """Whether the runtime may send this message again after this failure.

        A possibly delivered attempt is resent only through a port that
        dedupes it; otherwise the sending Task decides.
        """

        return self.retryable and (
            not self.possibly_delivered or port_supports_idempotency
        )


class RefusedRecipient(BaseModel):
    """One addressee a provider refused while accepting the message, and why."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: EndpointId
    reason: _NonEmptyText


class ProviderReceipt(BaseModel):
    """What the provider acknowledged, including whom it would not accept.

    A multi-recipient provider can accept the message and still refuse some of
    its addressees. That is a delivery outcome the sender has to learn about,
    so each refused recipient travels with the receipt together with the
    provider's reason; an empty tuple means every addressee was accepted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: _NonEmptyText
    refused_recipients: tuple[RefusedRecipient, ...] = ()
    im_conversation_id: str = ""


class GreetedActivation(BaseModel):
    """The activation of an IM account that ends when this greeting does.

    The commit that posts the greeting names it, so a send can never run
    before the activation it belongs to is known.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    profile_name: _NonEmptyText
    channel_id: ChannelId


class OutboundDelivery(BaseModel):
    """The recipient of one send and the attempts already made."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: EndpointId
    provider_target: ProviderTarget
    attempts: int = Field(default=0, ge=0)
    # When a send that certainly did not arrive is due again, and why it failed.
    next_attempt_at: OccurredAt | None = None
    last_error: DeliveryError | None = None
    # Whether a consumer has taken in the notice of this send's failure.
    failure_read: bool = Field(default=False, exclude_if=lambda value: not value)
    activation: GreetedActivation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DeliveryRecord(BaseModel):
    """Materialized state of one delivery identity, never a copied Message body."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    message_id: MessageId
    endpoint_id: EndpointId
    provider_target: ProviderTarget
    phase: DeliveryPhase = DeliveryPhase.PENDING
    completed_attempts: Annotated[int, Field(ge=0)] = 0
    active_attempt: AttemptOrdinal | None = None
    provider_receipt: ProviderReceipt | None = None
    last_error: DeliveryError | None = None
    abandon_reason: DeliveryAbandonReason | None = None
    # When the notice of this send's failure arrived as the Context's input,
    # and whether a consumer has taken that input in since.
    abandoned_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    failure_read: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _validate_phase_evidence(self) -> Self:
        if self.phase is DeliveryPhase.PENDING:
            if self.completed_attempts != 0 or self.active_attempt is not None:
                raise ValueError(
                    "pending DeliveryRecord cannot contain attempt evidence"
                )
            return self
        if self.phase is DeliveryPhase.ATTEMPTING:
            expected = self.completed_attempts + 1
            if self.active_attempt != expected:
                raise ValueError(
                    "attempting DeliveryRecord requires the next ordinal active; "
                    f"completed_attempts={self.completed_attempts!r} "
                    f"active_attempt={self.active_attempt!r}"
                )
            return self
        if self.active_attempt is not None:
            raise ValueError("non-attempting DeliveryRecord cannot have active_attempt")
        if self.phase is DeliveryPhase.RETRY_WAIT:
            if self.last_error is None or self.provider_receipt is not None:
                raise ValueError(
                    "retry-wait DeliveryRecord requires only failure evidence"
                )
            return self
        if self.phase is DeliveryPhase.SUCCEEDED:
            if self.provider_receipt is None or self.abandon_reason is not None:
                raise ValueError(
                    "succeeded DeliveryRecord requires only provider receipt"
                )
            return self
        if self.last_error is None or self.abandon_reason is None:
            raise ValueError("abandoned DeliveryRecord requires failure and reason")
        return self


_SETTLED_DELIVERY_PHASES = frozenset({DeliveryPhase.SUCCEEDED, DeliveryPhase.ABANDONED})


class DeliveryState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    deliveries: tuple[DeliveryRecord, ...] = ()
    circuit_breakers: tuple[CircuitBreakerRecord, ...] = ()

    @model_validator(mode="after")
    def _validate_unique_canonical_records(self) -> Self:
        ids = tuple(record.delivery_id for record in self.deliveries)
        if len(ids) != len(frozenset(ids)):
            raise ValueError(
                "DeliveryState.deliveries: expected unique DeliveryId values; "
                f"delivery_ids={ids!r}"
            )
        canonical = tuple(sorted(ids, key=str))
        if ids != canonical:
            raise ValueError(
                "DeliveryState.deliveries: expected canonical DeliveryId order; "
                f"delivery_ids={ids!r}"
            )
        providers = tuple(record.provider for record in self.circuit_breakers)
        if len(providers) != len(frozenset(providers)):
            raise ValueError(
                "DeliveryState.circuit_breakers: expected unique providers; "
                f"providers={providers!r}"
            )
        if providers != tuple(sorted(providers)):
            raise ValueError(
                "DeliveryState.circuit_breakers: expected canonical provider order; "
                f"providers={providers!r}"
            )
        return self

    # An index of `deliveries`, built at most once per tuple. It keeps the tuple
    # it indexed so a copy whose `deliveries` was replaced builds its own
    # rather than reading this one, which `model_copy` would carry over.
    @cached_property
    def _index(
        self,
    ) -> tuple[
        tuple[DeliveryRecord, ...],
        dict[DeliveryId, DeliveryRecord],
        tuple[DeliveryRecord, ...],
    ]:
        return (
            self.deliveries,
            {record.delivery_id: record for record in self.deliveries},
            tuple(
                record
                for record in self.deliveries
                if record.phase not in _SETTLED_DELIVERY_PHASES
            ),
        )

    def _current_index(
        self,
    ) -> tuple[
        tuple[DeliveryRecord, ...],
        dict[DeliveryId, DeliveryRecord],
        tuple[DeliveryRecord, ...],
    ]:
        index = self._index
        if index[0] is not self.deliveries:
            del self.__dict__["_index"]
            index = self._index
        return index

    def get(self, delivery_id: DeliveryId) -> DeliveryRecord | None:
        return self._current_index()[1].get(delivery_id)

    def unsettled(self) -> tuple[DeliveryRecord, ...]:
        """Every delivery not yet succeeded or abandoned, in canonical order."""

        return self._current_index()[2]

    def require(self, delivery_id: DeliveryId) -> DeliveryRecord:
        record = self.get(delivery_id)
        if record is None:
            raise KeyError(
                "DeliveryState.require: delivery does not exist; "
                f"delivery_id={delivery_id!r}"
            )
        return record

    def _place(self, delivery_id: DeliveryId) -> int:
        return bisect_left(
            self.deliveries, str(delivery_id), key=lambda item: str(item.delivery_id)
        )

    def with_added(self, record: DeliveryRecord) -> DeliveryState:
        """This state with one new delivery at its canonical place.

        Only the new record is checked: the others kept the order and
        uniqueness this state was built with.
        """

        place = self._place(record.delivery_id)
        if (
            place < len(self.deliveries)
            and self.deliveries[place].delivery_id == record.delivery_id
        ):
            raise ValueError(
                "DeliveryState.with_added: delivery already exists; "
                f"delivery_id={record.delivery_id!r}"
            )
        return DeliveryState.model_construct(
            deliveries=(
                *self.deliveries[:place],
                record,
                *self.deliveries[place:],
            ),
            circuit_breakers=self.circuit_breakers,
        )

    def with_replaced(self, record: DeliveryRecord) -> DeliveryState:
        """This state with one delivery's record replaced in place."""

        place = self._place(record.delivery_id)
        if (
            place == len(self.deliveries)
            or self.deliveries[place].delivery_id != record.delivery_id
        ):
            raise KeyError(
                "DeliveryState.with_replaced: delivery does not exist; "
                f"delivery_id={record.delivery_id!r}"
            )
        return DeliveryState.model_construct(
            deliveries=(
                *self.deliveries[:place],
                record,
                *self.deliveries[place + 1 :],
            ),
            circuit_breakers=self.circuit_breakers,
        )

    def circuit_breaker(self, provider: str) -> CircuitBreakerRecord:
        existing = next(
            (
                breaker
                for breaker in self.circuit_breakers
                if breaker.provider == provider
            ),
            None,
        )
        if existing is not None:
            return existing
        return CircuitBreakerRecord(provider=provider)


__all__ = [
    "CircuitBreakerPhase",
    "CircuitBreakerRecord",
    "DeliveryAbandonReason",
    "DeliveryError",
    "DeliveryPhase",
    "DeliveryRecord",
    "DeliveryState",
    "GreetedActivation",
    "OutboundDelivery",
    "ProviderReceipt",
    "RefusedRecipient",
]
