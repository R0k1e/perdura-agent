"""Post a Message: its row, its sends, and what its arrival changes.

A Message is written once, in the transaction that decides it may be posted.
The same transaction requests its sends to external recipients, records it as
an input when it asks this Context to act, gives that input to code that
awaits it, ends the waits it answers and appends it to the model context.
"""

from __future__ import annotations

import json

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.execution.workdir import attachment_relative_path
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.endpoint import (
    DASHBOARD_PLATFORM,
    EndpointKind,
    ImportedSpeakerRole,
    context_endpoint_id,
    dashboard_endpoint_id,
    imported_speaker_endpoint_id,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.channel_commands import AddChannelMember
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.channel_rows import (
    add_member,
    channel_members,
    channel_row,
    endpoint_row,
    is_member,
    message_row,
    register_endpoint,
    state_communication,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.endpoint_commands import RegisterEndpoint
from perdura.kernel.communication.history_import_commands import (
    IMPORT_CHANNEL_HISTORY,
    ImportChannelHistory,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    MessagePosted,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    ImportedEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_sections import ContextEntry, context_entry_id
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.rows import (
    MESSAGE,
    RESOURCE,
    SUBSCRIPTION,
    WORK_ITEM,
    ContextTransaction,
)
from perdura.kernel.context.section_rows import append_to_tail
from perdura.kernel.context.work.records import WorkWaitKind
from perdura.kernel.delivery.models import OutboundDelivery
from perdura.kernel.delivery.requests import send_request
from perdura.kernel.inbox.claims import receive_input
from perdura.kernel.messaging.row_commands import (
    RowCommand,
    command_content,
    row_command,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED
from perdura.primitive.endpoint_identity import CONTEXT_ENDPOINT_ROOT
from perdura.primitive.identities import CommandName, EndpointId, MessageId


def response_to(
    rows: RowReader, request_message_id: MessageId
) -> PostedCommunicationMessage | None:
    """The one interaction response to a card, None while it is open."""

    for reply in rows.where(MESSAGE, "reply_to", str(request_message_id)):
        if isinstance(reply.content, InteractionResponseContent):
            return reply
    return None


def write_post(
    tx: ContextTransaction, data: PostCommunicationMessage, *, sends: bool = True
) -> None:
    """Post one Message, and do in this transaction what its arrival causes.

    A delegated task is posted without sends: only the Agent it is for reads it.
    """

    members = channel_members(tx, data.channel_id)
    if data.expected_members is not None and data.expected_members != tuple(
        sorted(member.endpoint_id for member in members)
    ):
        raise ValueError("Prepared Channel membership changed before message commit")
    _write_message(tx, data, members)
    for attachment in data.attachments:
        if tx.get(RESOURCE, str(attachment.resource_id)) is None:
            raise ResourceNotRegistered(
                resource_id=attachment.resource_id,
                scope=ResourceScope.CONTEXT.value,
                location="validate_registered_context_resources",
                context=(
                    f"sender_endpoint_id={data.sender_endpoint_id!r} resource_ids="
                    f"{tuple(item.resource_id for item in data.attachments)!r}"
                ),
            )
    if sends:
        _request_sends(tx, data, members)


def _write_message(
    tx: ContextTransaction,
    data: PostCommunicationMessage,
    members: tuple[CommunicationEndpoint, ...],
) -> None:
    _require_postable(tx, data, members)
    posted = PostedCommunicationMessage(
        message_id=data.message_id,
        channel_id=data.channel_id,
        sender_endpoint_id=data.sender_endpoint_id,
        content=data.content,
        attachments=data.attachments,
        reply_to=data.reply_to,
        occurred_at=data.occurred_at,
        origin=data.origin,
        addressing=data.addressing,
        alert=data.alert,
        code_run_id=data.code_run_id,
        request_flags=data.request_flags,
    )
    tx.put(posted)
    position = tx.fact(
        data.message_id,
        MESSAGE_POSTED,
        MessagePosted(
            channel_id=data.channel_id,
            sender_endpoint_id=data.sender_endpoint_id,
            content=data.content,
            attachments=data.attachments,
            origin=data.origin,
            addressing=data.addressing,
            alert=data.alert,
            code_run_id=data.code_run_id,
            request_flags=data.request_flags,
        ),
        at=data.occurred_at,
        source=EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT, endpoint_id=data.sender_endpoint_id
        ),
        caused_by=data.caused_by,
        reply_to=data.reply_to,
    )
    own = context_endpoint_id(tx.context.context_id)
    if (
        not isinstance(data.content, InteractionRequestContent)
        and data.addressing is MessageAddressing.DIRECTED
        and data.sender_endpoint_id != own
        and any(member.endpoint_id == own for member in members)
    ):
        receive_input(
            tx,
            tx.facts[-1],
            position=position,
            schema_version=context_message_version(MESSAGE_POSTED),
            channel_id=data.channel_id,
        )
    record_arrival(tx, posted)


def record_arrival(tx: ContextTransaction, posted: PostedCommunicationMessage) -> None:
    """End the Work waits a Message answers, and show it to the model."""

    if posted.reply_to is not None and posted.sender_endpoint_id != context_endpoint_id(
        tx.context.context_id
    ):
        for item in tx.where(WORK_ITEM, "live", "1"):
            wait = item.waiting_for
            if (
                wait is not None
                and wait.kind is WorkWaitKind.MESSAGE
                and wait.target_id == posted.reply_to
            ):
                tx.put(item.model_copy(update={"waiting_for": None}))
    append_to_tail(tx, message_entry(tx.context, posted))


def attachment_expression(attachment: ResourceAttachment) -> str:
    """The path of one attached file, as the Agent's code writes it."""

    path = attachment_relative_path(str(attachment.resource_id), attachment.name)
    return f"me.agentdir / {path!r}"


def message_entry(
    context: ContextMetadata, posted: PostedCommunicationMessage
) -> ContextEntry:
    """A Message as the model reads it in its context."""

    content = posted.content
    body = (
        content.text
        if isinstance(content, TextMessageContent)
        else json.dumps(content.model_dump(mode="json"), ensure_ascii=False)
    )
    head = f"{posted.message_id} from {_sender(context, posted.sender_endpoint_id)}"
    if posted.channel_id != operator_channel_id(context.context_id):
        # The Context's own conversation is the rule; its channel id, which
        # the input names, is not repeated on every message.
        head += f" in {posted.channel_id}"
    if posted.reply_to is not None:
        head += f", replying to {posted.reply_to}"
    if posted.attachments:
        head += ", attached " + ", ".join(
            attachment_expression(item) for item in posted.attachments
        )
    return ContextEntry(
        id=context_entry_id("tail", "message", str(posted.message_id)),
        kind="message",
        text=f"{head}:\n{body}",
        sources=(str(posted.message_id),),
    )


def _sender(context: ContextMetadata, sender: EndpointId) -> str:
    if sender == context_endpoint_id(context.context_id):
        return "you"
    if sender == dashboard_endpoint_id(context.context_id):
        return "the person"
    parent = context.parent_context_id
    if parent is not None and sender == context_endpoint_id(parent):
        return "parent"
    # Another Agent is named by its Context id, which me.get resolves.
    return str(sender).removeprefix(CONTEXT_ENDPOINT_ROOT)


def _require_postable(
    tx: ContextTransaction,
    data: PostCommunicationMessage,
    members: tuple[CommunicationEndpoint, ...],
) -> None:
    content = data.content
    if tx.get(MESSAGE, str(data.message_id)) is not None:
        raise CommunicationTransitionError(
            "reduce_communication: duplicate Message identity; "
            f"message_id={data.message_id!r}"
        )
    if not channel_row(tx, data.channel_id).is_open:
        raise CommunicationTransitionError(
            "reduce_communication: posting requires open channel; "
            f"channel_id={data.channel_id!r}"
        )
    if not is_member(tx, data.channel_id, data.sender_endpoint_id):
        raise CommunicationTransitionError(
            "reduce_communication: sender membership required; "
            f"channel_id={data.channel_id!r} "
            f"sender_endpoint_id={data.sender_endpoint_id!r}"
        )
    parent = None if data.reply_to is None else message_row(tx, data.reply_to)
    if parent is not None and parent.channel_id != data.channel_id:
        raise CommunicationTransitionError(
            "reduce_communication: reply parent must belong to same channel; "
            f"parent_channel_id={parent.channel_id!r} "
            f"channel_id={data.channel_id!r}"
        )
    if isinstance(content, InteractionResponseContent):
        _require_answers(tx, data, content, parent)
    if isinstance(content, InteractionRequestContent):
        if data.sender_endpoint_id != context_endpoint_id(content.context_id):
            raise CommunicationTransitionError(
                "reduce_communication: interaction request requires its owning Context "
                "Endpoint; "
                f"sender_endpoint_id={data.sender_endpoint_id!r} "
                f"context_id={content.context_id!r}"
            )
        if not any(
            isinstance(descriptor := member.descriptor, ImEndpointDescriptor)
            and descriptor.owner_context_id == content.context_id
            for member in members
        ):
            raise CommunicationTransitionError(
                "Interaction request requires a human IM member owned by its Context"
            )


def _require_answers(
    tx: ContextTransaction,
    data: PostCommunicationMessage,
    content: InteractionResponseContent,
    card: PostedCommunicationMessage | None,
) -> None:
    if card is None or not isinstance(card.content, InteractionRequestContent):
        raise CommunicationTransitionError(
            "reduce_communication: interaction response reply parent must be "
            f"an interaction request; reply_to={data.reply_to!r}"
        )
    if response_to(tx, card.message_id) is not None:
        raise CommunicationTransitionError(
            "reduce_communication: interaction request already resolved; "
            f"reply_to={card.message_id!r}"
        )
    if content.response.intent is not card.content.request.intent:
        raise CommunicationTransitionError(
            "reduce_communication: interaction response intent mismatch; "
            f"request_intent={card.content.request.intent.value!r} "
            f"response_intent={content.response.intent.value!r}"
        )
    sender = endpoint_row(tx, data.sender_endpoint_id).endpoint.descriptor
    if (
        not isinstance(sender, ImEndpointDescriptor)
        or sender.owner_context_id != card.content.context_id
    ):
        raise CommunicationTransitionError(
            "reduce_communication: interaction response requires an authorized "
            "IM Endpoint owned by the request Context; "
            f"sender_endpoint_id={data.sender_endpoint_id!r} "
            f"context_id={card.content.context_id!r}"
        )


def require_post_source(tx: ContextTransaction, data: PostCommunicationMessage) -> None:
    """Refuse a Message whose stated author cannot post it now.

    An authoring Step, or an Operation of one, no longer exists in a Context:
    the conversion ended them, so a Message that names one of this Context is
    refused.
    """

    context = tx.context
    if (
        context.lifecycle is not ContextLifecycle.OPEN
        or context.opened_message_id is None
    ):
        raise ContextCommandRefused("Context does not admit new communication")
    if data.receiving_run_id is not None:
        raise ValueError(f"Run is absent: {data.receiving_run_id}")
    sender = endpoint_row(tx, data.sender_endpoint_id).endpoint.descriptor
    origin, content = data.origin, data.content
    if origin is not None:
        if (
            not isinstance(sender, ContextEndpointDescriptor)
            or sender.context_id != origin.context_id
        ):
            raise ContextCommandRefused(
                "Communication provenance must match its actual registered sending Context"
            )
        held = isinstance(origin, OperationCommunicationOrigin)
        if origin.context_id == context.context_id:
            raise ContextCommandRefused(
                "Permission request has no exact live originating operation"
                if held
                else "Communication requires its exact active originating Step"
            )
        if held:
            raise ContextCommandRefused(
                "Operation permission requests belong to their actual Context"
            )
    if not isinstance(content, InteractionRequestContent):
        return
    if content.run_id is not None:
        raise ContextCommandRefused(
            "Interaction request requires an available Run in its owning Context"
        )
    # A card is sent by the Context it belongs to, with no execution behind it.
    own = (
        origin is None
        and content.context_id == context.context_id
        and isinstance(sender, ContextEndpointDescriptor)
        and sender.context_id == context.context_id
    )
    if content.subscription_id is not None:
        subscription = tx.get(SUBSCRIPTION, str(content.subscription_id))
        if not own or subscription is None or subscription.cancelled:
            raise ContextCommandRefused(
                "A subscription's approval requires its active subscription"
            )
    elif not own:
        raise ContextCommandRefused("A CodeRun's card is sent by its own Context")


def _request_sends(
    tx: ContextTransaction,
    data: PostCommunicationMessage,
    members: tuple[CommunicationEndpoint, ...],
) -> None:
    """Request every send of this Message in the commit that posts it."""

    if data.code_run_id is not None:
        _require_checked_accounts(data, members)
    targets = (
        _direct_targets(tx, data, members)
        if data.delivery_targets
        else tuple(
            target
            for member in members
            if member.endpoint_id != data.sender_endpoint_id
            and (target := _im_target(member)) is not None
        )
    )
    if len({target.endpoint_id for target in targets}) != len(targets):
        raise ValueError(
            "A Message goes to each recipient once; "
            f"message_id={data.message_id!r} send_count={len(targets)}"
        )
    for target in targets:
        if _reads_the_message_itself(target):
            continue
        fact_id, request = send_request(
            tx.context.context_id,
            data.message_id,
            OutboundDelivery(
                endpoint_id=target.endpoint_id,
                provider_target=target.provider_target,
                activation=data.greets_for,
            ),
        )
        state_communication(
            tx,
            fact_id,
            SYSCALL_REQUESTED,
            request,
            at=data.occurred_at,
            caused_by=data.message_id,
        )
        tx.put(
            NativeOperationRecord(
                operation_id=request.operation_id,
                context_id=request.context_id,
                run_id=None,
                host_handle_source_operation_id=None,
                origin=request.origin,
                request=request.request,
                request_message_id=fact_id,
                requested_at=data.occurred_at,
                deadline_at=None,
                phase=OperationPhase.REQUEST_COMMITTED,
                delivery=request.delivery,
            )
        )


def _reads_the_message_itself(target: DirectDeliveryTarget) -> bool:
    """A Dashboard shows the stored Message, so nothing is sent to it."""

    return (
        isinstance(target.provider_target, ImDeliveryTarget)
        and target.provider_target.provider == DASHBOARD_PLATFORM
    )


def _direct_targets(
    tx: ContextTransaction,
    data: PostCommunicationMessage,
    members: tuple[CommunicationEndpoint, ...],
) -> tuple[DirectDeliveryTarget, ...]:
    joined = {member.endpoint_id for member in members}

    def require(endpoint_id: EndpointId, named: str) -> None:
        endpoint_row(tx, endpoint_id)
        if endpoint_id not in joined:
            raise ValueError(
                f"plan_provider_deliveries: {named} must belong to the target "
                f"Channel; channel_id={data.channel_id!r} endpoint_id={endpoint_id!r}"
            )

    for target in data.delivery_targets:
        require(target.endpoint_id, "delivery endpoint")
        envelope = target.provider_target
        if isinstance(envelope, EmailDeliveryTarget):
            for endpoint_id in (
                *envelope.to_endpoint_ids,
                *envelope.cc_endpoint_ids,
                *envelope.bcc_endpoint_ids,
                *envelope.reply_to_endpoint_ids,
            ):
                require(endpoint_id, "direct target endpoint")
    return data.delivery_targets


def _im_target(member: CommunicationEndpoint) -> DirectDeliveryTarget | None:
    descriptor = member.descriptor
    if not isinstance(descriptor, ImEndpointDescriptor) or (
        descriptor.setup_person and descriptor.session is None
    ):
        return None
    return DirectDeliveryTarget(
        endpoint_id=member.endpoint_id,
        provider_target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            binding=HostControlDeliveryBinding(),
            provider=descriptor.platform,
            chat_id=descriptor.session or descriptor.connection,
            profile_id=descriptor.profile_id,
            profile_owner=descriptor.profile_owner,
        ),
    )


def _require_checked_accounts(
    data: PostCommunicationMessage, members: tuple[CommunicationEndpoint, ...]
) -> None:
    """Refuse code's post to an external chat whose account nobody checked.

    The Host itself posts on a Channel without naming an account; code never
    does, so a missing target means the caller skipped the permission check.
    """

    checked = {
        target.endpoint_id
        for target in data.delivery_targets
        if isinstance(target.provider_target, ImDeliveryTarget)
        and isinstance(target.provider_target.binding, PreparedAccountDeliveryBinding)
    }
    if any(
        member.endpoint_id != data.sender_endpoint_id
        and member.endpoint_id not in checked
        and isinstance(member.descriptor, ImEndpointDescriptor)
        and member.descriptor.platform != DASHBOARD_PLATFORM
        for member in members
    ):
        raise PermissionError(
            "A CodeRun's message to an external chat requires its checked account"
        )


def post_message(tx: ContextTransaction, data: PostCommunicationMessage) -> None:
    require_post_source(tx, data)
    write_post(tx, data)


def import_channel_history(tx: ContextTransaction, data: ImportChannelHistory) -> None:
    """Add a transcript from outside: its two speakers, and what each said.

    An imported Message asks nobody to act, so it is no input and goes out to
    nobody.
    """

    channel_row(tx, data.channel_id)
    speakers = {
        role: imported_speaker_endpoint_id(data.source, data.conversation, role)
        for role in (ImportedSpeakerRole.USER, ImportedSpeakerRole.ASSISTANT)
    }
    fact_ids = iter(data.fact_message_ids)
    for role, endpoint_id in speakers.items():
        register_endpoint(
            tx,
            RegisterEndpoint(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=ImportedEndpointDescriptor(
                        kind=EndpointKind.IMPORTED,
                        source=data.source,
                        conversation=data.conversation,
                        role=role,
                        name=(
                            "Imported User"
                            if role is ImportedSpeakerRole.USER
                            else "Imported Assistant"
                        ),
                    ),
                ),
                message_id=next(fact_ids),
                occurred_at=data.occurred_at,
            ),
        )
    for endpoint_id in speakers.values():
        add_member(
            tx,
            AddChannelMember(
                channel_id=data.channel_id,
                endpoint_id=endpoint_id,
                message_id=next(fact_ids),
                occurred_at=data.occurred_at,
            ),
        )
    members = channel_members(tx, data.channel_id)
    for item, message_id in zip(data.messages, fact_ids, strict=True):
        _write_message(
            tx,
            PostCommunicationMessage(
                channel_id=data.channel_id,
                sender_endpoint_id=speakers[item.role],
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=item.content
                ),
                attachments=(),
                message_id=message_id,
                occurred_at=data.occurred_at,
                reply_to=None,
                origin=None,
                addressing=MessageAddressing.AMBIENT,
            ),
            members,
        )


def _imported_content(data: ImportChannelHistory) -> object:
    content = command_content(data)
    if not isinstance(content, dict):
        raise TypeError("A Command's content is an object")
    return {name: item for name, item in content.items() if name != "fact_message_ids"}


MESSAGE_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    POST_MESSAGE: row_command(PostCommunicationMessage, post_message),
    IMPORT_CHANNEL_HISTORY: row_command(
        ImportChannelHistory, import_channel_history, _imported_content
    ),
}


__all__ = [
    "MESSAGE_COMMANDS",
    "message_entry",
    "post_message",
    "record_arrival",
    "require_post_source",
    "response_to",
    "write_post",
]
