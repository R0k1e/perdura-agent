"""A receiver's input reference to the sole Message in its Channel owner's store."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    EndpointProjection,
)
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.routing import DeliveryBasis, DeliveryRouting
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.inputs import inbox_id
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.kernel.run.inbox_models import RunInboxFrame
from perdura.kernel.run.models import RunPhase
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

RECEIVE_CONTEXT_MESSAGE = CommandName("context.receive_message")
CONTEXT_MESSAGE_RECEIVED = parse_message_name("context.message_received")


class ContextMessageReceived(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    source_context_id: ContextId
    source_message_id: MessageId
    source_frame: RunInboxFrame
    channel: ChannelDefinition
    endpoints: tuple[CommunicationEndpoint, ...]
    members: tuple[EndpointId, ...]
    attachments: tuple[ResourceAttachment, ...]
    # Source, target and basis of this delivery. Absent on receipts recorded
    # before deliveries stated their basis.
    routing: DeliveryRouting | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The flags of the sender's work, absent when they are not known.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    def source_framed_message(
        self, definitions: EffectiveMessageDefinitionRegistry
    ) -> FramedMessage:
        version, message = self.source_frame.framed_message(definitions)
        payload = require_closed_frozen_model_instance(
            message.data, model_type=MessagePosted, location="received_message.source"
        )
        return version, Message(
            meta=message.meta,
            data=payload.model_copy(update={"attachments": self.attachments}),
        )


class ReceiveContextMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: ContextMessageReceived
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _state(state: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="received_message.state"
    )


def input_frame(state: ContextState, input_message_id: MessageId) -> RunInboxFrame:
    """What the input of a Run says: a received message as its sender wrote it."""

    frame = state.inbox.frame(inbox_id(state, input_message_id))
    if frame.meta.name != CONTEXT_MESSAGE_RECEIVED:
        return frame
    return ContextMessageReceived.model_validate(frame.payload).source_frame


def _request(data: BaseModel) -> ReceiveContextMessage:
    return require_closed_frozen_model_instance(
        data, model_type=ReceiveContextMessage, location="received_message.request"
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    request, context = _request(data), _state(state)
    if (
        request.payload.context_id != context.record.context_id
        or context.record.lifecycle is not ContextLifecycle.OPEN
    ):
        raise ValueError("Message receiver requires its open owning Context")
    if request.payload.source_context_id == context.record.context_id:
        raise ValueError("A local Message is already in its canonical owner's store")
    return (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=CONTEXT_MESSAGE_RECEIVED,
                source=request.source,
                at=request.occurred_at,
            ),
            data=request.payload,
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    context = _state(state)
    received = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextMessageReceived,
        location="received_message.fact",
    )
    frame = received.source_frame
    if (
        frame.message_id != received.source_message_id
        or frame.meta.name != MESSAGE_POSTED
    ):
        raise ValueError("Received input requires its exact canonical source Message")
    payload = MessagePosted.model_validate(frame.payload)
    routing = received.routing
    routed = routing is not None and routing.basis is DeliveryBasis.REPLY_CHAIN
    if (
        not routed and payload.channel_id != received.channel.channel_id
    ) or context_endpoint_id(context.record.context_id) not in received.members:
        raise ValueError(
            "Received input requires the receiver's canonical Channel membership"
        )
    if any(
        item.source_context_id == received.source_context_id
        and item.source_message_id == received.source_message_id
        for item in context.conversation_inputs
    ):
        raise ValueError("Canonical source Message was already received")
    communication = context.communication
    endpoints = (
        *communication.endpoints,
        *(
            EndpointProjection(endpoint=item, registered_at=frame.meta.at)
            for item in received.endpoints
            if all(
                known.endpoint.endpoint_id != item.endpoint_id
                for known in communication.endpoints
            )
        ),
    )
    channels = communication.channels
    if all(
        item.definition.channel_id != received.channel.channel_id for item in channels
    ):
        channels = (
            *channels,
            ChannelProjection(definition=received.channel, created_at=frame.meta.at),
        )
    memberships = (
        *communication.memberships,
        *(
            ChannelMembership(
                channel_id=received.channel.channel_id, endpoint_id=member
            )
            for member in received.members
            if not communication.is_member(received.channel.channel_id, member)
        ),
    )
    posted = PostedCommunicationMessage(
        message_id=received.source_message_id,
        channel_id=received.channel.channel_id,
        sender_endpoint_id=payload.sender_endpoint_id,
        content=payload.content,
        attachments=received.attachments,
        # A routed copy answers the receiver's own delegation message.
        reply_to=routing.reply_to
        if routed and routing is not None
        else frame.meta.reply_to,
        occurred_at=frame.meta.at,
        origin=payload.origin,
        addressing=payload.addressing,
        alert=payload.alert,
        code_run_id=payload.code_run_id,
        request_flags=payload.request_flags
        if received.request_flags is None
        else received.request_flags,
    )
    projected = communication.model_copy(
        update={
            "endpoints": endpoints,
            "channels": channels,
            "memberships": memberships,
            "messages": (*communication.messages, posted),
        }
    )
    owner = next(
        (
            run
            for run in reversed(context.runs)
            if run.phase in {RunPhase.QUEUED, RunPhase.RUNNING}
        ),
        None,
    )
    item = ContextConversationInput(
        message_id=message.meta.id,
        source_context_id=received.source_context_id,
        source_message_id=received.source_message_id,
        channel_id=posted.channel_id,
        position=LogPosition(context.log_position + 1),
        assigned_run_id=None if owner is None else owner.invocation.run_id,
    )
    return context.model_copy(
        update={
            "communication": projected,
            "conversation_inputs": (*context.conversation_inputs, item),
        }
    )


def received_message_commands() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=RECEIVE_CONTEXT_MESSAGE,
            actor_scope=ActorScope.CONTEXT,
            input_model=ReceiveContextMessage,
            fingerprint_projector=default_fingerprint_projector(ReceiveContextMessage),
            authorizer=lambda data, state: _request(data).payload.context_id
            == _state(state).record.context_id,
            decision=_decide,
            emitted_message_names=(CONTEXT_MESSAGE_RECEIVED,),
        ),
    )


def received_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=CONTEXT_MESSAGE_RECEIVED,
            scope=MessageScope.CONTEXT,
            payload=ContextMessageReceived,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )
