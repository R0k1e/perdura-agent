"""What an incoming IM event asks of the sends and activations of a Context."""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.execution.syscall import MessageOperationOrigin, OperationOutcome
from perdura.abi.plugin.gateway import GatewayProfileId, IMAccountPermissionIdentity
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.delivery.models import GreetedActivation
from perdura.kernel.messaging.rows import RowPage, RowReader, row_key
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ChannelId, EndpointId, MessageId, OperationId


class Activation(NamedTuple):
    """One activation of an IM account; it has no outcome while it is open."""

    operation_id: OperationId
    outcome: OperationOutcome | None


class AwaitedPerson(NamedTuple):
    """An open activation whose greeting waits for its person to write first."""

    operation_id: OperationId
    message_id: MessageId
    target: ImDeliveryTarget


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
    return _activation(rows, _greeted(greeting))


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
        activation = _activation(rows, _greeted(greeting))
        if activation.outcome is None:
            return AwaitedPerson(activation.operation_id, _message_of(greeting), target)
    return None


def _message_of(send: NativeOperationRecord) -> MessageId:
    if not isinstance(send.origin, MessageOperationOrigin):
        raise TypeError("An outbound send belongs to its Message")
    return send.origin.message_id


def _greeted(send: NativeOperationRecord) -> GreetedActivation:
    if send.delivery is None or send.delivery.activation is None:
        raise TypeError("A greeting names the activation it belongs to")
    return send.delivery.activation


def _activation(rows: RowReader, greeted: GreetedActivation) -> Activation:
    call = rows.get(OPERATION, greeted.operation_id)
    if call is None:
        raise LookupError(
            f"A greeting names an unknown activation; {greeted.operation_id=!r}"
        )
    return Activation(call.operation_id, call.outcome)


__all__ = [
    "Activation",
    "AwaitedPerson",
    "activation_awaiting_person",
    "delivered_message",
    "latest_activation",
]
