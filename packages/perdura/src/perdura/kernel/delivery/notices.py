"""What the end of an outbound send tells its sender, and who has read it.

The end of a send is an input of the Context that made it. While no execution
has taken in the end of a failed send, the failure is the person's to see: the
Dashboard lists it among its attention alerts and the workspace is not
reclaimed from under it.
"""

from __future__ import annotations

from perdura.abi.notice.message_transform import (
    IMActivationUserAction,
    normalize_agent_visible_data,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import parse_endpoint_id
from perdura.kernel.communication.messages import (
    EmailDeliveryTarget,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.delivery.sends import Send
from perdura.primitive.identities import EndpointId, MessageId
from pydantic import BaseModel, ConfigDict, JsonValue

# How the model reads the two ends.
_DELIVERED = "communication.delivery_succeeded"
_ABANDONED = "communication.delivery_abandoned"

UNCERTAIN_DELIVERY_NOTE = (
    "This message may or may not have been delivered. Check before sending it again."
)


class VisibleDeliveryAbandoned(BaseModel):
    """A send that ended without an acknowledgement, in plain words.

    `outcome_note` says so when the last attempt may have reached the
    provider: whether to send it again is then the Agent's decision.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    subject: str | None
    error_detail: str
    outcome_note: str | None


class VisibleRefusedRecipient(BaseModel):
    """One addressee the server refused while it accepted the message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    recipient: str
    reason: str


class VisibleDeliverySucceeded(BaseModel):
    """An accepted send, with every recipient the server refused and its reason."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    subject: str | None
    refused_recipients: tuple[VisibleRefusedRecipient, ...]


def notice_of(
    send: Send, action: IMActivationUserAction | None
) -> tuple[str, JsonValue]:
    """How the model reads the end of a send, with the action a person owes."""

    target = send.delivery.provider_target
    subject = target.subject if isinstance(target, EmailDeliveryTarget) else None
    receipt = send.receipt
    if receipt is not None:
        return _DELIVERED, normalize_agent_visible_data(
            VisibleDeliverySucceeded(
                message_id=send.message_id,
                subject=subject,
                refused_recipients=tuple(
                    VisibleRefusedRecipient(
                        recipient=_mailbox_address(refused.endpoint_id),
                        reason=refused.reason,
                    )
                    for refused in receipt.refused_recipients
                ),
            )
        )
    error = send.error
    if error is None:
        raise ValueError("Only a send that has ended tells its sender")
    visible = normalize_agent_visible_data(
        VisibleDeliveryAbandoned(
            message_id=send.message_id,
            subject=subject,
            error_detail=error.detail,
            outcome_note=UNCERTAIN_DELIVERY_NOTE if error.possibly_delivered else None,
        )
    )
    if action is not None:
        visible["activation"] = action.model_dump(mode="json")
    return _ABANDONED, visible


def refused_before_inbound(send: Send) -> IMActivationUserAction | None:
    """The action an activation greeting refused before inbound asks of a person.

    It is read from facts that never change once the greeting has ended, so
    the notice stays the same input whatever the activation does later.
    """

    error, target = send.error, send.delivery.provider_target
    if (
        not send.settled
        or error is None
        or error.category is not DeliveryErrorCategory.UNSUPPORTED_CAPABILITY
        or error.possibly_delivered
        or not isinstance(target, ImDeliveryTarget)
        or not target.setup_person
        or not isinstance(target.binding, PreparedAccountDeliveryBinding)
    ):
        return None
    return IMActivationUserAction(
        platform=target.provider, name=target.binding.account.profile_name
    )


def _mailbox_address(endpoint_id: EndpointId) -> str:
    parsed = parse_endpoint_id(endpoint_id)
    if parsed is None or not parsed.mailbox_address:
        raise ValueError(
            "A refused email recipient requires a mailbox EndpointId; "
            f"endpoint_id={endpoint_id!r}"
        )
    return parsed.mailbox_address


__all__ = [
    "UNCERTAIN_DELIVERY_NOTE",
    "VisibleDeliveryAbandoned",
    "VisibleDeliverySucceeded",
    "VisibleRefusedRecipient",
    "notice_of",
    "refused_before_inbound",
]
