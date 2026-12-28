"""The outbound sends of a Context on its rows, and what the end of one causes."""

from __future__ import annotations

import json

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.channel import SentMessageDelivery, SentMessageDeliveryState
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM, context_endpoint_id
from perdura.kernel.communication.channel_rows import channel_members
from perdura.kernel.communication.messages import (
    EmailDeliveryTarget,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.context_tail import fact_entry_id
from perdura.kernel.context.entry_text import entry_showing
from perdura.kernel.context.rows import (
    ENDPOINT,
    INFERENCE,
    MESSAGE,
    OPERATION,
    ContextTransaction,
    active_inference,
    context_of,
    may_start_inference,
)
from perdura.kernel.context.section_rows import append_to_tail
from perdura.kernel.delivery.models import OutboundDelivery
from perdura.kernel.delivery.notices import notice_of, refused_before_inbound
from perdura.kernel.delivery.sends import Send, send_of
from perdura.kernel.inbox.claims import receive_own_fact, sound_input
from perdura.kernel.messaging.rows import RowPage, RowReader, row_key
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES, SyscallEnded
from perdura.primitive.identities import EndpointId, MessageId
from pydantic import JsonValue


def open_sends(rows: RowReader) -> tuple[Send, ...]:
    """The sends that have not ended, in the order the Messages were posted."""

    return tuple(
        send
        for operation in rows.where(OPERATION, *OPERATION.unfinished)
        if (send := send_of(operation)) is not None
    )


def sends_in_turn(rows: RowReader) -> tuple[Send, ...]:
    """The open sends that wait for no other one, in the same order.

    What one code sends to one external chat or mailbox arrives in the order it
    was posted, so a send stands behind an earlier one that is still to be tried
    again. Another recipient and what other code sent do not wait for it.
    """

    waiting = open_sends(rows)
    if len(waiting) < 2:
        return waiting
    held: set[tuple[str, EndpointId]] = set()
    in_turn: list[Send] = []
    for send in waiting:
        message = rows.get(MESSAGE, str(send.message_id))
        code = None if message is None else message.code_run_id
        reached = (
            set() if code is None else {(code, to) for to in _recipients(send.delivery)}
        )
        if held.isdisjoint(reached):
            in_turn.append(send)
        held |= reached
    return tuple(in_turn)


def _recipients(delivery: OutboundDelivery) -> tuple[EndpointId, ...]:
    target = delivery.provider_target
    if isinstance(target, EmailDeliveryTarget):
        return (
            *target.to_endpoint_ids,
            *target.cc_endpoint_ids,
            *target.bcc_endpoint_ids,
        )
    return (delivery.endpoint_id,)


def sends_of(rows: RowReader, message_id: MessageId) -> tuple[Send, ...]:
    """The sends of one Message, one for each external recipient."""

    return tuple(
        send
        for operation in rows.where(OPERATION, "sends_message", row_key(message_id))
        if (send := send_of(operation)) is not None
    )


def unread_failed_sends(
    rows: RowReader, *, owner_available: bool = True
) -> tuple[Send, ...]:
    """Failed sends left to the person, oldest first."""

    return tuple(
        sorted(
            (
                send
                for operation in rows.where(OPERATION, "failed_unread", "1")
                if (send := send_of(operation)) is not None
                and _needs_attention(rows, send, owner_available=owner_available)
            ),
            key=lambda send: float(send.operation.terminal_at or 0),
        )
    )


def _needs_attention(rows: RowReader, send: Send, *, owner_available: bool) -> bool:
    if not _is_told(rows, send):
        return True
    end = send.operation.terminal_message_id
    notice = None if end is None else sound_input(rows, end)
    if notice is None:
        return not owner_available
    reader = notice.claimed_by
    if reader is None:
        if (
            owner_available
            and not notice.ended
            and (active_inference(rows) is not None or may_start_inference(rows))
        ):
            return False
    elif reader.kind is not InputClaimKind.INFERENCE:
        return False
    elif owner_available:
        inference = rows.sound_row(INFERENCE, reader.consumer_id)
        if (
            inference is None
            or inference.lifecycle is None
            or inference.lifecycle.settled_at is None
        ):
            return False
    message = rows.get(MESSAGE, str(send.message_id))
    if message is None:
        return False
    recipients = set(_recipients(send.delivery))
    page = RowPage(
        lookup=("sender", row_key(message.channel_id, message.sender_endpoint_id)),
        after=rows.number(MESSAGE, str(send.message_id)),
        limit=64,
    )
    while later := rows.page(MESSAGE, page):
        for _, posted in later:
            if any(
                not recipients.isdisjoint(_recipients(retry.delivery))
                for retry in sends_of(rows, posted.message_id)
            ):
                return False
        page = page._replace(after=later[-1][0])
    return True


def shown_on_dashboard(rows: RowReader, message_id: MessageId) -> bool:
    """Whether a Dashboard reads this Message, which storing it delivered."""

    posted = rows.get(MESSAGE, str(message_id))
    return posted is not None and any(
        member.endpoint_id != posted.sender_endpoint_id
        and isinstance(member.descriptor, ImEndpointDescriptor)
        and member.descriptor.platform == DASHBOARD_PLATFORM
        for member in channel_members(rows, posted.channel_id)
    )


def unreached_author(rows: RowReader, posted: PostedCommunicationMessage) -> str | None:
    """Why whoever wrote the Message this one answers does not get it."""

    answered = (
        None if posted.reply_to is None else rows.get(MESSAGE, str(posted.reply_to))
    )
    author = None if answered is None else answered.unreached_author
    return (
        None
        if author is None
        else f"{author.name} is not reached; the reply stands only in this Channel"
    )


def message_delivery(rows: RowReader, message_id: MessageId) -> SentMessageDelivery:
    """Whether one posted Message was delivered, read from its sends.

    An unsettled send outranks a failed one, because the Message's outcome is
    not known until every send of it has ended.
    """

    found = sends_of(rows, message_id)
    if not found:
        return SentMessageDelivery(
            message_id=message_id,
            state=SentMessageDeliveryState.DELIVERED
            if shown_on_dashboard(rows, message_id)
            else SentMessageDeliveryState.NOT_ROUTED,
        )
    if any(not send.settled for send in found):
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.PENDING
        )
    error = next((send.error for send in found if not send.delivered), None)
    if error is None:
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.DELIVERED
        )
    return SentMessageDelivery(
        message_id=message_id,
        state=SentMessageDeliveryState.FAILED,
        error_category=error.category.value,
        error_detail=error.detail,
        possibly_delivered=error.possibly_delivered,
    )


def tell_sender(tx: ContextTransaction, send: Send) -> None:
    """Make the end this commit just wrote an input of the Context that sent.

    A greeting tells through its activation, except one the provider refused
    until the person writes: that notice names the action somebody owes.
    """

    if context_of(tx).lifecycle is not ContextLifecycle.OPEN or not _is_told(tx, send):
        return
    receive_own_fact(tx, SyscallEnded(operation_id=send.operation.operation_id))
    kind, body = send_notice(tx, send)
    append_to_tail(
        tx,
        entry_showing(
            fact_entry_id("delivery", str(tx.facts[-1].meta.id)),
            "delivery",
            f"{kind}: " + json.dumps(body, ensure_ascii=False),
            sources=(str(send.message_id),),
        ),
    )


def send_notice(rows: RowReader, send: Send) -> tuple[str, JsonValue]:
    """The kind and the body under which the model reads the end of a send."""

    greeted, target = send.delivery.activation, send.delivery.provider_target
    action = None if greeted is None else refused_before_inbound(send)
    if greeted is not None and action is not None:
        activation = rows.get(OPERATION, str(greeted.operation_id))
        if (
            activation is None
            or activation.outcome is not None
            or not isinstance(target, ImDeliveryTarget)
            or setup_conversation(rows, target) is not None
        ):
            # Nobody has to write any more.
            action = None
    return notice_of(send, action)


def ended_send(rows: RowReader, name: MessageName, body: JsonValue) -> Send | None:
    """The send whose end an input of this name is, None for every other input."""

    if name not in CALL_END_MESSAGE_NAMES or not isinstance(body, dict):
        return None
    return send_of(rows.get(OPERATION, str(body["operation_id"])))


def _is_told(rows: RowReader, send: Send) -> bool:
    """Whether the end of a send is an input of the Context that made it."""

    if send.delivery.activation is not None:
        return refused_before_inbound(send) is not None
    return _code_sent(rows, send)


def _code_sent(rows: RowReader, send: Send) -> bool:
    """Whether code of this Context sent it. A card has its own reply."""

    posted = rows.get(MESSAGE, str(send.message_id))
    return (
        posted is not None
        and posted.code_run_id is not None
        and posted.sender_endpoint_id
        == context_endpoint_id(context_of(rows).context_id)
        and not isinstance(posted.content, InteractionRequestContent)
    )


def setup_conversation(
    rows: RowReader, target: ImDeliveryTarget
) -> ImEndpointDescriptor | None:
    """The conversation in which the greeted person reaches this account."""

    if (
        not isinstance(target.binding, PreparedAccountDeliveryBinding)
        or not target.setup_person
    ):
        return None
    account = target.binding.account
    return next(
        (
            descriptor
            for row in rows.all(ENDPOINT)
            if isinstance(descriptor := row.endpoint.descriptor, ImEndpointDescriptor)
            and descriptor.session is not None
            and descriptor.setup_person == target.setup_person
            and descriptor.setup_account == account
        ),
        None,
    )


__all__ = [
    "ended_send",
    "message_delivery",
    "open_sends",
    "send_notice",
    "sends_in_turn",
    "sends_of",
    "setup_conversation",
    "shown_on_dashboard",
    "tell_sender",
    "unread_failed_sends",
]
