"""What the end of an outbound send tells its sender, and who has read it.

The end of a send is an input of the Context that made it. While no execution
has taken in the end of a failed send, the failure is the person's to see: the
Dashboard lists it among its attention alerts and the workspace is not
reclaimed from under it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.message_transform import (
    IMActivationUserAction,
    normalize_agent_visible_data,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import context_endpoint_id, parse_endpoint_id
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import IMActivationDelivery, IMActivationIdentity
from perdura.kernel.communication.messages import (
    EmailDeliveryTarget,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.delivery.sends import Send, send_of, sends
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import EndpointId, MessageId, OperationId
from pydantic import BaseModel, ConfigDict, JsonValue

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.inbox.entries import InboxEntry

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


def ended_send(state: ContextState, entry: InboxEntry) -> Send | None:
    """The send whose end this input is, None for every other input."""

    body = entry.body
    if entry.name not in CALL_END_MESSAGE_NAMES or not isinstance(body, dict):
        return None
    return send_of(state.current_operations.get(OperationId(str(body["operation_id"]))))


def tells_its_sender(state: ContextState, send: Send) -> bool:
    """Whether the end of a send is an input of the Context that made it.

    Interaction requests have their own replies, and an activation greeting its
    activation's result, except a greeting the provider refused until the
    person writes first: that notice tells the Agent the action its pending
    activation needs.
    """

    if _refused_until_the_person_writes(state, send) is not None:
        return True
    posted = message_by_id(state.communication, send.message_id)
    return (
        posted is not None
        and posted.code_run_id is not None
        and posted.sender_endpoint_id == context_endpoint_id(state.record.context_id)
        and not isinstance(posted.content, InteractionRequestContent)
        and not any(
            greeting.message_id == send.message_id
            for _, greeting in _activation_greetings(state)
        )
    )


def send_notice(state: ContextState, send: Send) -> tuple[str, JsonValue]:
    """The kind and the body under which the model reads the end of a send."""

    return notice_of(send, _pending_user_action(state, send))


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


def unread_failed_sends(state: ContextState) -> tuple[Send, ...]:
    """Each failed send of a workspace or child that no consumer read, oldest first."""

    if state.record.layer is AgentRole.PERSONAL:
        return ()
    return tuple(
        sorted(
            (
                send
                for send in sends(state.current_operations).values()
                if send.settled
                and not send.delivered
                and not send.delivery.failure_read
            ),
            key=lambda send: float(send.operation.terminal_at or 0),
        )
    )


def mark_failed_sends_read(state: ContextState) -> ContextState:
    """This state with each failed send whose end was claimed marked as read.

    Only live inputs change, so only they are read.
    """

    operations = state.current_operations
    for entry in state.inbox.entries:
        if not entry.claimed or (send := ended_send(state, entry)) is None:
            continue
        if send.delivered or send.delivery.failure_read:
            continue
        operations = state.operations.replace(
            send.operation.model_copy(
                update={
                    "delivery": send.delivery.model_copy(update={"failure_read": True})
                }
            )
        )
        state = state.model_copy(update={"operations": operations})
    return state


def _refused_until_the_person_writes(
    state: ContextState, send: Send
) -> IMActivationUserAction | None:
    greets = any(
        greeting.message_id == send.message_id
        for _, greeting in _activation_greetings(state)
    )
    return refused_before_inbound(send) if greets else None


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


def _pending_user_action(
    state: ContextState, send: Send
) -> IMActivationUserAction | None:
    """The action a refused greeting names while its activation still needs it."""

    action = _refused_until_the_person_writes(state, send)
    target = send.delivery.provider_target
    if (
        action is None
        or not isinstance(target, ImDeliveryTarget)
        or not isinstance(target.binding, PreparedAccountDeliveryBinding)
        or any(
            isinstance((descriptor := row.endpoint.descriptor), ImEndpointDescriptor)
            and descriptor.session is not None
            and descriptor.setup_person == target.setup_person
            and descriptor.setup_account == target.binding.account
            for row in state.communication.endpoints
        )
        or not any(
            operation.outcome is None and greeting.message_id == send.message_id
            for operation, greeting in _activation_greetings(state)
        )
    ):
        return None
    return action


def _activation_greetings(
    state: ContextState,
) -> tuple[tuple[OperationRecord, IMActivationDelivery], ...]:
    """Each IM activation with the greeting it waits for."""

    found: list[tuple[OperationRecord, IMActivationDelivery]] = []
    for operation in state.operations.operations:
        arguments = operation.request.arguments
        if (
            operation.request.name != IMOperation.ACTIVATION.value
            or not isinstance(arguments, dict)
            or not isinstance(identity := arguments.get("identity"), dict)
        ):
            continue
        greeting = IMActivationIdentity.model_validate(identity).delivery
        if greeting is not None:
            found.append((operation, greeting))
    return tuple(found)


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
    "ended_send",
    "mark_failed_sends_read",
    "notice_of",
    "refused_before_inbound",
    "send_notice",
    "tells_its_sender",
    "unread_failed_sends",
]
