"""What an outbound send adds to its Operation: whom it reaches and how far it got."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.kernel.communication.messages import ProviderTarget
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

DELIVER_MESSAGE = SyscallName("message.deliver")

_NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

_RETRYABLE_ERROR_CATEGORIES = frozenset(
    {
        DeliveryErrorCategory.TIMEOUT,
        DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
        DeliveryErrorCategory.RATE_LIMITED,
    }
)


class DeliveryError(BaseModel):
    """One failed attempt, as stated by the site that saw it fail.

    ``possibly_delivered`` is true when the request may already have reached
    the provider: only the producer knows how far the send got. Such an attempt
    is repeated only by a gateway that promises idempotency; else its sender decides.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: DeliveryErrorCategory
    detail: _NonEmptyText
    possibly_delivered: bool = False

    @property
    def retryable(self) -> bool:
        """Whether the provider itself was out of reach, whatever it received."""

        return self.category in _RETRYABLE_ERROR_CATEGORIES

    def recorded(self) -> SyscallError:
        """This failure as the error its Operation ends with."""

        return SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode(self.category.value),
            developer=DeveloperDiagnostic(summary=self.detail),
            agent_sentence=self.detail,
            expected=True,
            details=self.model_dump(mode="json"),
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


class DeliveryBreaker(BaseModel):
    """A Context's current failure streak and pause for one provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    failures: int = Field(default=0, ge=0)
    opened_until: OccurredAt | None = None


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


__all__ = [
    "DELIVER_MESSAGE",
    "DeliveryBreaker",
    "DeliveryError",
    "GreetedActivation",
    "OutboundDelivery",
    "ProviderReceipt",
    "RefusedRecipient",
]
