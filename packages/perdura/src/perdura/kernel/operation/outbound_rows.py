"""What a card and an incoming IM event ask of the sends of a Context."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum, unique
from typing import NamedTuple

from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.plugin.gateway import GatewayProfileId, IMAccountPermissionIdentity
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.delivery.models import DeliveryError, ProviderReceipt
from perdura.kernel.messaging.rows import RowPage, RowReader, row_key
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ChannelId, EndpointId, MessageId, OperationId


@unique
class SendState(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"


class MessageSend(NamedTuple):
    """How a Message fares at its provider.

    The error says why it failed or may not have arrived; on a pending send
    it is the failure of the latest attempt.
    """

    state: SendState
    operation_id: OperationId
    receipt_id: str
    error: DeliveryError | None


class Activation(NamedTuple):
    """One activation of an IM account; it has no outcome while it is open."""

    operation_id: OperationId
    outcome: OperationOutcome | None


class AwaitedPerson(NamedTuple):
    """An open activation whose greeting waits for its person to write first."""

    operation_id: OperationId
    message_id: MessageId
    target: ImDeliveryTarget


def sends_of_messages(
    rows: RowReader, message_ids: Iterable[MessageId]
) -> Mapping[MessageId, tuple[MessageSend, ...]]:
    """The sends of each Message, one for each external recipient.

    A Message without one is left out: storing it is what shows it on the
    Dashboard.
    """

    return {
        message_id: tuple(_send(row) for row in found)
        for message_id in message_ids
        if (found := rows.where(OPERATION, "sends_message", row_key(message_id)))
    }


def delivered_message(
    rows: RowReader, endpoint_id: EndpointId, receipt_id: str
) -> MessageId | None:
    """The Message this Context sent as the provider message of this id."""

    found = rows.where(OPERATION, "receipt", row_key(endpoint_id, receipt_id))
    if len(found) > 1:
        raise RuntimeError(
            "One provider message names two sends; "
            f"endpoint_id={endpoint_id!r} receipt_id={receipt_id!r}"
        )
    return _message_of(found[0]) if found else None


def sent_as(
    rows: RowReader, message_id: MessageId, endpoint_id: EndpointId, receipt_id: str
) -> bool:
    """Whether a Message went to this chat as the provider message of this id.

    A send without a receipt may be the one: it is under way, or its end was
    never learned.
    """

    return any(
        _send(row).receipt_id in {"", receipt_id}
        for row in rows.where(OPERATION, "sends_message", row_key(message_id))
        if row.delivery is not None and row.delivery.endpoint_id == endpoint_id
    )


def send_under_way(rows: RowReader, endpoint_id: EndpointId) -> bool:
    """Whether a provider is being asked to deliver a Message to this chat."""

    return any(
        row.delivery is not None
        and row.delivery.endpoint_id == endpoint_id
        and row.phase is OperationPhase.EXECUTING
        for row in rows.where(OPERATION, *OPERATION.unfinished)
    )


def latest_activation(
    rows: RowReader,
    *,
    platform: str,
    name: str,
    channel_id: ChannelId,
    sender_id: str,
) -> Activation | None:
    """The newest activation of an account that greeted this Channel or person."""

    newest = [
        page[0]
        for lookup, greeted in (
            ("greeted_channel", channel_id),
            ("greeted_person", sender_id),
        )
        if (
            page := rows.page(
                OPERATION,
                RowPage(
                    lookup=(lookup, row_key(platform, name, greeted)),
                    limit=1,
                    newest_first=True,
                ),
            )
        )
    ]
    if not newest:
        return None
    _number, greeting = max(newest, key=lambda numbered: numbered[0])
    return _activation(rows, greeting)


def activation_awaiting_person(
    rows: RowReader,
    *,
    profile_id: GatewayProfileId,
    profile_owner: IMProfileOwner,
    platform: str,
    account: IMAccountPermissionIdentity,
    person_id: str,
) -> AwaitedPerson | None:
    """The open activation whose greeting goes to this person from this account."""

    for greeting in rows.where(
        OPERATION, "awaited_person", row_key(profile_id, person_id)
    ):
        delivery = greeting.delivery
        target = None if delivery is None else delivery.provider_target
        if (
            not isinstance(target, ImDeliveryTarget)
            or not isinstance(target.binding, PreparedAccountDeliveryBinding)
            or target.profile_owner != profile_owner
            or target.provider != platform
            or target.binding.account.account_identity != account.principal
            or target.binding.account.service_identity != account.service
        ):
            continue
        activation = _activation(rows, greeting)
        if activation is not None and activation.outcome is None:
            return AwaitedPerson(activation.operation_id, _message_of(greeting), target)
    return None


def _send(row: NativeOperationRecord) -> MessageSend:
    if row.delivery is None:
        raise TypeError("An outbound send states its delivery")
    if row.outcome is None:
        return MessageSend(
            SendState.PENDING, row.operation_id, "", row.delivery.last_error
        )
    if row.outcome is OperationOutcome.SUCCEEDED:
        receipt = ProviderReceipt.model_validate(row.succeeded_result.value)
        return MessageSend(SendState.SENT, row.operation_id, receipt.receipt_id, None)
    if row.error is None:
        raise ValueError(f"A send ended without a reason; {row.operation_id=!r}")
    return MessageSend(
        SendState.UNKNOWN
        if row.outcome is OperationOutcome.OUTCOME_UNKNOWN
        else SendState.FAILED,
        row.operation_id,
        "",
        DeliveryError.model_validate(row.error.details),
    )


def _message_of(send: NativeOperationRecord) -> MessageId:
    if not isinstance(send.origin, MessageOperationOrigin):
        raise TypeError("An outbound send belongs to its Message")
    return send.origin.message_id


def _activation(rows: RowReader, send: NativeOperationRecord) -> Activation | None:
    """The activation a greeting names; None when it was never recorded.

    The greeting is committed first, so a Host that stops between the two
    leaves a greeting without its activation.
    """

    if send.delivery is None or send.delivery.activation is None:
        raise TypeError("A greeting names the activation it belongs to")
    call = rows.get(OPERATION, send.delivery.activation.operation_id)
    return None if call is None else Activation(call.operation_id, call.outcome)


__all__ = [
    "Activation",
    "AwaitedPerson",
    "MessageSend",
    "SendState",
    "activation_awaiting_person",
    "delivered_message",
    "latest_activation",
    "send_under_way",
    "sends_of_messages",
    "sent_as",
]
