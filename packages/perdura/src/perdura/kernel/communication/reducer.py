"""Pure state reducer and derived communication views."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    EndpointAuthorityBinding,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    CHANNEL_RENAMED,
    DELIVERY_REQUESTED,
    ENDPOINT_REGISTERED,
    ENDPOINT_REMOVED,
    MEMBER_ADDED,
    MEMBER_REMOVED,
    READ_CURSOR_ADVANCED,
    ChannelClosed,
    ChannelCreated,
    ChannelRenamed,
    EndpointRegistered,
    EndpointRemoved,
    MemberAdded,
    MemberRemoved,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
    resolve_endpoint_authority,
)
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict


class CommunicationTransitionError(CommandRefusal, ValueError):
    """A communication Message violates state-transition invariants."""


class ChannelProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    definition: ChannelDefinition
    created_at: OccurredAt
    is_open: bool = True


class EndpointProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint: CommunicationEndpoint
    registered_at: OccurredAt


class ChannelMembership(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId


class ChannelReadCursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    reader_endpoint_id: EndpointId
    through_message_id: MessageId
    through_index: int


class CommunicationState(BaseModel):
    """Complete materialized communication slice owned by one Job."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoints: tuple[EndpointProjection, ...] = ()
    channels: tuple[ChannelProjection, ...] = ()
    memberships: tuple[ChannelMembership, ...] = ()
    messages: tuple[PostedCommunicationMessage, ...] = ()
    channel_read_cursors: tuple[ChannelReadCursor, ...] = ()

    def endpoint(self, endpoint_id: EndpointId) -> EndpointProjection:
        endpoint = next(
            (
                item
                for item in self.endpoints
                if item.endpoint.endpoint_id == endpoint_id
            ),
            None,
        )
        if endpoint is None:
            raise CommunicationTransitionError(
                "CommunicationState.endpoint: endpoint does not exist; "
                f"endpoint_id={endpoint_id!r} endpoint_count={len(self.endpoints)}"
            )
        return endpoint

    def endpoint_authority_bindings(self) -> tuple[EndpointAuthorityBinding, ...]:
        """Every registered endpoint's resolved authority, the sole input
        `AgentViewContext.endpoint_authorities` needs
        (MESSAGE-AUTHORITY-003)."""

        return tuple(
            EndpointAuthorityBinding(
                endpoint_id=projection.endpoint.endpoint_id,
                authority=resolve_endpoint_authority(projection.endpoint.descriptor),
                context_id=projection.endpoint.descriptor.context_id
                if isinstance(projection.endpoint.descriptor, ContextEndpointDescriptor)
                else None,
            )
            for projection in self.endpoints
        )

    def channel(self, channel_id: ChannelId) -> ChannelProjection:
        channel = next(
            (
                item
                for item in self.channels
                if item.definition.channel_id == channel_id
            ),
            None,
        )
        if channel is None:
            raise CommunicationTransitionError(
                "CommunicationState.channel: channel does not exist; "
                f"channel_id={channel_id!r} channel_count={len(self.channels)}"
            )
        return channel

    def is_member(self, channel_id: ChannelId, endpoint_id: EndpointId) -> bool:
        return any(
            membership.channel_id == channel_id
            and membership.endpoint_id == endpoint_id
            for membership in self.memberships
        )

    def channel_read_cursor(
        self,
        channel_id: ChannelId,
        reader_endpoint_id: EndpointId,
    ) -> ChannelReadCursor | None:
        return next(
            (
                item
                for item in self.channel_read_cursors
                if item.channel_id == channel_id
                and item.reader_endpoint_id == reader_endpoint_id
            ),
            None,
        )

    def posted_message(self, message_id: MessageId) -> PostedCommunicationMessage:
        posted = next(
            (item for item in self.messages if item.message_id == message_id),
            None,
        )
        if posted is None:
            raise CommunicationTransitionError(
                "CommunicationState.posted_message: reply parent or cursor target "
                f"does not exist; message_id={message_id!r}"
            )
        return posted

    def interaction_response_for(
        self,
        request_message_id: MessageId,
    ) -> PostedCommunicationMessage | None:
        return next(
            (
                message
                for message in self.messages
                if isinstance(message.content, InteractionResponseContent)
                and message.reply_to == request_message_id
            ),
            None,
        )


def effective_channel_read_cursor_target(
    state: CommunicationState,
    channel_id: ChannelId,
    reader_endpoint_id: EndpointId,
    through_message_id: MessageId,
) -> MessageId:
    if not state.is_member(channel_id, reader_endpoint_id):
        raise CommunicationTransitionError(
            "effective_channel_read_cursor_target: channel cursor reader membership "
            "required; "
            f"channel_id={channel_id!r} reader_endpoint_id={reader_endpoint_id!r}"
        )
    target = state.posted_message(through_message_id)
    if target.channel_id != channel_id:
        raise CommunicationTransitionError(
            "effective_channel_read_cursor_target: channel cursor target belongs to "
            "another channel; "
            f"target_channel_id={target.channel_id!r} channel_id={channel_id!r}"
        )
    target_index = state.messages.index(target)
    previous = state.channel_read_cursor(channel_id, reader_endpoint_id)
    if previous is not None and target_index < previous.through_index:
        return previous.through_message_id
    return through_message_id


def reduce_communication(state: BaseModel, message: Message) -> CommunicationState:
    """Apply one communication fact and enforce all state invariants."""

    current = require_closed_frozen_model_instance(
        state,
        model_type=CommunicationState,
        location="reduce_communication.state",
    )
    return _reduce_message(current, message)


def _reduce_message(
    state: CommunicationState,
    message: Message,
) -> CommunicationState:
    name = message.meta.name
    if name == ENDPOINT_REGISTERED:
        payload = _payload(message, EndpointRegistered)
        if any(
            endpoint.endpoint.endpoint_id == payload.endpoint.endpoint_id
            for endpoint in state.endpoints
        ):
            raise CommunicationTransitionError(
                "reduce_communication: duplicate endpoint registration; "
                f"endpoint_id={payload.endpoint.endpoint_id!r}"
            )
        projection = EndpointProjection(
            endpoint=payload.endpoint,
            registered_at=message.meta.at,
        )
        return state.model_copy(update={"endpoints": (*state.endpoints, projection)})
    if name == ENDPOINT_REMOVED:
        payload = _payload(message, EndpointRemoved)
        state.endpoint(payload.endpoint_id)
        if any(item.endpoint_id == payload.endpoint_id for item in state.memberships):
            raise CommunicationTransitionError(
                "reduce_communication: endpoint removal requires prior membership "
                f"removal facts; endpoint_id={payload.endpoint_id!r}"
            )
        remaining = tuple(
            endpoint
            for endpoint in state.endpoints
            if endpoint.endpoint.endpoint_id != payload.endpoint_id
        )
        return state.model_copy(update={"endpoints": remaining})
    if name == CHANNEL_CREATED:
        payload = _payload(message, ChannelCreated)
        if any(
            channel.definition.channel_id == payload.channel.channel_id
            for channel in state.channels
        ):
            raise CommunicationTransitionError(
                "reduce_communication: duplicate channel creation; "
                f"channel_id={payload.channel.channel_id!r}"
            )
        projection = ChannelProjection(
            definition=payload.channel,
            created_at=message.meta.at,
        )
        return state.model_copy(update={"channels": (*state.channels, projection)})
    if name == CHANNEL_RENAMED:
        payload = _payload(message, ChannelRenamed)
        channel = state.channel(payload.channel_id)
        if not channel.is_open:
            raise CommunicationTransitionError(
                "reduce_communication: channel rename requires an open channel; "
                f"channel_id={payload.channel_id!r}"
            )
        renamed_definition = channel.definition.model_copy(
            update={"name": payload.name}
        )
        channels = tuple(
            item.model_copy(update={"definition": renamed_definition})
            if item.definition.channel_id == payload.channel_id
            else item
            for item in state.channels
        )
        return state.model_copy(update={"channels": channels})
    if name == CHANNEL_CLOSED:
        payload = _payload(message, ChannelClosed)
        channel = state.channel(payload.channel_id)
        if not channel.is_open:
            raise CommunicationTransitionError(
                "reduce_communication: channel already closed; "
                f"channel_id={payload.channel_id!r}"
            )
        channels = tuple(
            item.model_copy(update={"is_open": False})
            if item.definition.channel_id == payload.channel_id
            else item
            for item in state.channels
        )
        return state.model_copy(update={"channels": channels})
    if name == MEMBER_ADDED:
        payload = _payload(message, MemberAdded)
        channel = state.channel(payload.channel_id)
        state.endpoint(payload.endpoint_id)
        if not channel.is_open:
            raise CommunicationTransitionError(
                "reduce_communication: membership requires open channel; "
                f"channel_id={payload.channel_id!r}"
            )
        if state.is_member(payload.channel_id, payload.endpoint_id):
            raise CommunicationTransitionError(
                "reduce_communication: duplicate membership; "
                f"channel_id={payload.channel_id!r} endpoint_id={payload.endpoint_id!r}"
            )
        membership = ChannelMembership(
            channel_id=payload.channel_id,
            endpoint_id=payload.endpoint_id,
        )
        return state.model_copy(
            update={"memberships": (*state.memberships, membership)}
        )
    if name == MEMBER_REMOVED:
        payload = _payload(message, MemberRemoved)
        if not state.is_member(payload.channel_id, payload.endpoint_id):
            raise CommunicationTransitionError(
                "reduce_communication: membership does not exist; "
                f"channel_id={payload.channel_id!r} endpoint_id={payload.endpoint_id!r}"
            )
        memberships = tuple(
            item
            for item in state.memberships
            if not (
                item.channel_id == payload.channel_id
                and item.endpoint_id == payload.endpoint_id
            )
        )
        return state.model_copy(update={"memberships": memberships})
    if name == MESSAGE_POSTED:
        return _reduce_message_posted(state, message)
    if name == READ_CURSOR_ADVANCED:
        return _reduce_channel_cursor(state, _payload(message, ReadCursorAdvanced))
    if name == DELIVERY_REQUESTED:
        return state
    raise CommunicationTransitionError(
        "reduce_communication: expected registered communication Message; "
        f"message_id={message.meta.id!r} name={name!r}"
    )


def _request_is_resolved(
    state: CommunicationState,
    request_message_id: MessageId,
) -> bool:
    return state.interaction_response_for(request_message_id) is not None


def _reduce_message_posted(
    state: CommunicationState,
    message: Message,
) -> CommunicationState:
    payload = _payload(message, MessagePosted)
    if any(item.message_id == message.meta.id for item in state.messages):
        raise CommunicationTransitionError(
            "reduce_communication: duplicate Message identity; "
            f"message_id={message.meta.id!r}"
        )
    channel = state.channel(payload.channel_id)
    if not channel.is_open:
        raise CommunicationTransitionError(
            "reduce_communication: posting requires open channel; "
            f"channel_id={payload.channel_id!r}"
        )
    if not state.is_member(payload.channel_id, payload.sender_endpoint_id):
        raise CommunicationTransitionError(
            "reduce_communication: sender membership required; "
            f"channel_id={payload.channel_id!r} "
            f"sender_endpoint_id={payload.sender_endpoint_id!r}"
        )
    parent = None
    if message.meta.reply_to is not None:
        parent = state.posted_message(message.meta.reply_to)
        if parent.channel_id != payload.channel_id:
            raise CommunicationTransitionError(
                "reduce_communication: reply parent must belong to same channel; "
                f"parent_channel_id={parent.channel_id!r} "
                f"channel_id={payload.channel_id!r}"
            )
    if isinstance(payload.content, InteractionResponseContent):
        if parent is None or not isinstance(parent.content, InteractionRequestContent):
            raise CommunicationTransitionError(
                "reduce_communication: interaction response reply parent must be "
                f"an interaction request; reply_to={message.meta.reply_to!r}"
            )
        if _request_is_resolved(state, parent.message_id):
            raise CommunicationTransitionError(
                "reduce_communication: interaction request already resolved; "
                f"reply_to={parent.message_id!r}"
            )
        if payload.content.response.intent is not parent.content.request.intent:
            raise CommunicationTransitionError(
                "reduce_communication: interaction response intent mismatch; "
                f"request_intent={parent.content.request.intent.value!r} "
                f"response_intent={payload.content.response.intent.value!r}"
            )
        sender = state.endpoint(payload.sender_endpoint_id).endpoint.descriptor
        if not isinstance(sender, ImEndpointDescriptor) or (
            sender.owner_context_id != parent.content.context_id
        ):
            raise CommunicationTransitionError(
                "reduce_communication: interaction response requires an authorized "
                "IM Endpoint owned by the request Context; "
                f"sender_endpoint_id={payload.sender_endpoint_id!r} "
                f"context_id={parent.content.context_id!r}"
            )
    if isinstance(payload.content, InteractionRequestContent) and (
        payload.sender_endpoint_id != context_endpoint_id(payload.content.context_id)
    ):
        raise CommunicationTransitionError(
            "reduce_communication: interaction request requires its owning Context "
            "Endpoint; "
            f"sender_endpoint_id={payload.sender_endpoint_id!r} "
            f"context_id={payload.content.context_id!r}"
        )
    if isinstance(payload.content, InteractionRequestContent) and not any(
        membership.channel_id == payload.channel_id
        and isinstance(
            descriptor := state.endpoint(membership.endpoint_id).endpoint.descriptor,
            ImEndpointDescriptor,
        )
        and descriptor.owner_context_id == payload.content.context_id
        for membership in state.memberships
    ):
        raise CommunicationTransitionError(
            "Interaction request requires a human IM member owned by its Context"
        )
    posted = PostedCommunicationMessage(
        message_id=message.meta.id,
        channel_id=payload.channel_id,
        sender_endpoint_id=payload.sender_endpoint_id,
        content=payload.content,
        attachments=payload.attachments,
        reply_to=message.meta.reply_to,
        occurred_at=message.meta.at,
        origin=payload.origin,
        addressing=payload.addressing,
        alert=payload.alert,
        code_run_id=payload.code_run_id,
        request_flags=payload.request_flags,
    )
    return state.model_copy(update={"messages": (*state.messages, posted)})


def _reduce_channel_cursor(
    state: CommunicationState,
    payload: ReadCursorAdvanced,
) -> CommunicationState:
    effective_target_id = effective_channel_read_cursor_target(
        state,
        payload.channel_id,
        payload.reader_endpoint_id,
        payload.through_message_id,
    )
    target = state.posted_message(effective_target_id)
    target_index = state.messages.index(target)
    cursor = ChannelReadCursor(
        channel_id=payload.channel_id,
        reader_endpoint_id=payload.reader_endpoint_id,
        through_message_id=effective_target_id,
        through_index=target_index,
    )
    remaining = tuple(
        item
        for item in state.channel_read_cursors
        if not (
            item.channel_id == payload.channel_id
            and item.reader_endpoint_id == payload.reader_endpoint_id
        )
    )
    return state.model_copy(update={"channel_read_cursors": (*remaining, cursor)})


def _payload[PayloadT: BaseModel](
    message: Message,
    payload_type: type[PayloadT],
) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=payload_type,
        location=(
            "reduce_communication.message.data "
            f"message_id={message.meta.id!r} name={message.meta.name!r}"
        ),
    )


__all__ = [
    "ChannelMembership",
    "ChannelProjection",
    "ChannelReadCursor",
    "CommunicationState",
    "CommunicationTransitionError",
    "EndpointProjection",
    "effective_channel_read_cursor_target",
    "reduce_communication",
]
