"""What the row of an outbound send is found by."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from perdura.abi.execution.syscall import MessageOperationOrigin, OperationOutcome
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.delivery.models import ProviderReceipt
from perdura.kernel.messaging.rows import row_key
from perdura.kernel.operation.records import NativeOperationRecord


def _sends_message(row: NativeOperationRecord) -> str | None:
    """The Message this Operation sends, one row for each external recipient."""

    if row.delivery is None or not isinstance(row.origin, MessageOperationOrigin):
        return None
    return row_key(row.origin.message_id)


def _receipt(row: NativeOperationRecord) -> str | None:
    """The provider's id of a Message it accepted, which a reply names."""

    if row.delivery is None or row.outcome is not OperationOutcome.SUCCEEDED:
        return None
    receipt = ProviderReceipt.model_validate(row.succeeded_result.value)
    return row_key(row.delivery.endpoint_id, receipt.receipt_id)


def _greeted_channel(row: NativeOperationRecord) -> str | None:
    delivery = row.delivery
    if (
        delivery is None
        or delivery.activation is None
        or not isinstance(delivery.provider_target, ImDeliveryTarget)
    ):
        return None
    activation = delivery.activation
    return row_key(
        delivery.provider_target.provider,
        activation.profile_name,
        activation.channel_id,
    )


def _greeted_person(row: NativeOperationRecord) -> str | None:
    delivery = row.delivery
    if (
        delivery is None
        or delivery.activation is None
        or not isinstance(delivery.provider_target, ImDeliveryTarget)
        or not delivery.provider_target.setup_person
    ):
        return None
    return row_key(
        delivery.provider_target.provider,
        delivery.activation.profile_name,
        delivery.provider_target.setup_person,
    )


def _awaited_person(row: NativeOperationRecord) -> str | None:
    """The person whose first message shows the conversation of a new account."""

    delivery = row.delivery
    if delivery is None or delivery.activation is None:
        return None
    target = delivery.provider_target
    if (
        not isinstance(target, ImDeliveryTarget)
        or not isinstance(target.binding, PreparedAccountDeliveryBinding)
        or not target.setup_person
        or target.profile_id is None
    ):
        return None
    return row_key(target.profile_id, target.setup_person)


def _failed_unread(row: NativeOperationRecord) -> str | None:
    """A send that ended without arriving, unless its end is known as read."""

    if (
        row.delivery is None
        or row.outcome in (None, OperationOutcome.SUCCEEDED)
        or row.delivery.failure_read
    ):
        return None
    return "1"


SEND_LOOKUPS: Mapping[str, Callable[[NativeOperationRecord], str | None]] = {
    "sends_message": _sends_message,
    "receipt": _receipt,
    "failed_unread": _failed_unread,
    "greeted_channel": _greeted_channel,
    "greeted_person": _greeted_person,
    "awaited_person": _awaited_person,
}

__all__ = ["SEND_LOOKUPS"]
