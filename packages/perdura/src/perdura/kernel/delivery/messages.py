"""Typed fact payloads for the durable provider delivery lifecycle."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.delivery.models import (
    CircuitBreakerRecord,
    DeliveryAbandonReason,
    DeliveryError,
    ProviderReceipt,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.primitive.identities import DeliveryId, MessageId
from pydantic import BaseModel, ConfigDict

DELIVERY_ATTEMPTED: MessageName = parse_message_name("communication.delivery_attempted")
DELIVERY_SUCCEEDED: MessageName = parse_message_name("communication.delivery_succeeded")
DELIVERY_FAILED: MessageName = parse_message_name("communication.delivery_failed")
DELIVERY_ABANDONED: MessageName = parse_message_name("communication.delivery_abandoned")


class DeliveryAttempted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    attempt: AttemptOrdinal
    circuit_breaker: CircuitBreakerRecord


class DeliverySucceeded(BaseModel):
    """The provider accepted a delivery; the sending Context reads it.

    `message_id` and `subject` name what was sent the way
    `DeliveryAbandoned` names it, so an accepted send and a failed one reach
    their sender in one shape.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    message_id: MessageId
    provider_receipt: ProviderReceipt
    circuit_breaker: CircuitBreakerRecord
    subject: str | None = None


class DeliveryFailed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    error: DeliveryError
    circuit_breaker: CircuitBreakerRecord


class DeliveryAbandoned(BaseModel):
    """Terminal abandonment of a delivery the sending Task's Mailbox reads.

    MBX-013: before this
    field addition, ``reason`` was the only fact recorded, so the sending
    Task never learned what was being delivered or what the last provider
    error actually said. ``error`` carries the same ``DeliveryError`` shape
    ``DeliveryFailed`` already carries (single authority, no duplicate
    error envelope). ``subject`` carries the best identifying text this
    aggregate has for what was being sent: ``EmailDeliveryTarget.subject``
    when the provider target is email, ``None`` for a target (such as IM)
    whose own record carries no content-identifying field -- the delivery
    command decision (``decide_record_outcome``) is a pure reduction over
    already-committed delivery/schedule state with no access to the
    original communication Message body, so a subject can only be stated
    here when the provider target itself already carries one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    message_id: MessageId
    reason: DeliveryAbandonReason
    error: DeliveryError
    subject: str | None = None


__all__ = [
    "DELIVERY_ABANDONED",
    "DELIVERY_ATTEMPTED",
    "DELIVERY_FAILED",
    "DELIVERY_SUCCEEDED",
    "DeliveryAbandoned",
    "DeliveryAttempted",
    "DeliveryFailed",
    "DeliverySucceeded",
]
