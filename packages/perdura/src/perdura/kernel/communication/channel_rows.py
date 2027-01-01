"""The Commands on endpoints, Channels, their members and read cursors.

An endpoint, a Channel, a membership and a read cursor are one row each. A
Channel that closes and an endpoint that goes lose their memberships in the
same transaction, one fact for each. A closed Channel keeps its row, and its
Messages stay readable.
"""

from __future__ import annotations

from itertools import count

from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import (
    DASHBOARD_CONNECTION,
    DASHBOARD_PLATFORM,
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CLOSE_CHANNEL,
    CREATE_CHANNEL,
    REMOVE_MEMBER,
    RENAME_CHANNEL,
    AddChannelMember,
    CloseChannel,
    CreateChannel,
    RemoveChannelMember,
    RenameChannel,
)
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    CommunicationTransitionError,
    EndpointProjection,
)
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    REMOVE_ENDPOINT,
    RegisterEndpoint,
    RemoveEndpoint,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    CHANNEL_RENAMED,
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
    ReadCursorAdvanced,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    EndpointDescriptor,
    ImEndpointDescriptor,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
)
from perdura.kernel.context.commands import ContextCommandRefused, OpenContext
from perdura.kernel.context.rows import (
    CHANNEL,
    ENDPOINT,
    INPUT,
    MEMBERSHIP,
    MESSAGE,
    READ_CURSOR,
    ContextTransaction,
    context_of,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel

_CURSOR_PAGE = 50


def endpoint_row(rows: RowReader, endpoint_id: EndpointId) -> EndpointProjection:
    held = rows.get(ENDPOINT, str(endpoint_id))
    if held is None:
        raise CommunicationTransitionError(
            "CommunicationState.endpoint: endpoint does not exist; "
            f"endpoint_id={endpoint_id!r} endpoint_count={len(rows.all(ENDPOINT))}"
        )
    return held


def channel_row(rows: RowReader, channel_id: ChannelId) -> ChannelProjection:
    held = rows.get(CHANNEL, str(channel_id))
    if held is None:
        raise CommunicationTransitionError(
            "CommunicationState.channel: channel does not exist; "
            f"channel_id={channel_id!r} channel_count={len(rows.all(CHANNEL))}"
        )
    return held


def message_row(rows: RowReader, message_id: MessageId) -> PostedCommunicationMessage:
    held = rows.get(MESSAGE, str(message_id))
    if held is None:
        raise CommunicationTransitionError(
            "CommunicationState.posted_message: reply parent or cursor target "
            f"does not exist; message_id={message_id!r}"
        )
    return held


def is_member(rows: RowReader, channel_id: ChannelId, endpoint_id: EndpointId) -> bool:
    return rows.get(MEMBERSHIP, str(channel_id), str(endpoint_id)) is not None


def operator_channel(
    rows: RowReader, context_id: ContextId
) -> ChannelProjection | None:
    """The open Channel a Context and its person talk in, None without both."""

    identity = operator_channel_id(context_id)
    channel = rows.get(CHANNEL, str(identity))
    if (
        channel is None
        or not channel.is_open
        or not is_member(rows, identity, context_endpoint_id(context_id))
        or not is_member(rows, identity, dashboard_endpoint_id(context_id))
    ):
        return None
    return channel


def channel_members(
    rows: RowReader, channel_id: ChannelId
) -> tuple[CommunicationEndpoint, ...]:
    """The endpoints in a Channel, in the order they joined."""

    return tuple(
        endpoint_row(rows, member.endpoint_id).endpoint
        for member in rows.where(MEMBERSHIP, "channel", str(channel_id))
    )


def channel_owner(rows: RowReader, channel_id: ChannelId) -> ContextId:
    """The Context whose store holds a Channel this Context takes part in.

    An owner that posted only inputs that ended still owns it.
    """

    own = context_of(rows).context_id
    received = rows.readable(INPUT, RowPage(lookup=("channel", str(channel_id))))
    owners = {
        item.source_context_id
        for _number, item in received
        if not isinstance(item, StoredRowInvalid) and item.source_context_id != own
    }
    if len(owners) > 1:
        raise ValueError("A Channel requires one canonical owning Context")
    for _number, item in received:
        if (
            not owners
            and isinstance(item, StoredRowInvalid)
            and rows.number(MESSAGE, item.key) is None
        ):
            # It came from the owner, which only this row names.
            raise item
    return next(iter(owners), own)


def state_communication(
    tx: ContextTransaction,
    message_id: MessageId,
    name: MessageName,
    data: BaseModel,
    *,
    at: OccurredAt,
    caused_by: MessageId | None = None,
) -> None:
    """Append one fact the Context itself states about its conversations."""

    tx.fact(
        message_id,
        name,
        data,
        at=at,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("actor:context:communication"),
        ),
        caused_by=caused_by,
    )


def register_endpoint(tx: ContextTransaction, data: RegisterEndpoint) -> None:
    endpoint_id = data.endpoint.endpoint_id
    if tx.get(ENDPOINT, str(endpoint_id)) is not None:
        raise CommunicationTransitionError(
            "reduce_communication: duplicate endpoint registration; "
            f"endpoint_id={endpoint_id!r}"
        )
    tx.put(EndpointProjection(endpoint=data.endpoint, registered_at=data.occurred_at))
    state_communication(
        tx,
        data.message_id,
        ENDPOINT_REGISTERED,
        EndpointRegistered(endpoint=data.endpoint),
        at=data.occurred_at,
    )


def remove_endpoint(tx: ContextTransaction, data: RemoveEndpoint) -> None:
    endpoint = endpoint_row(tx, data.endpoint_id)
    _remove_members(
        tx,
        tuple(
            member
            for member in tx.all(MEMBERSHIP)
            if member.endpoint_id == data.endpoint_id
        ),
        data.membership_message_ids,
        location="decide_remove_endpoint",
        at=data.occurred_at,
    )
    tx.delete(endpoint)
    state_communication(
        tx,
        data.message_id,
        ENDPOINT_REMOVED,
        EndpointRemoved(endpoint_id=data.endpoint_id),
        at=data.occurred_at,
    )


def create_channel(tx: ContextTransaction, data: CreateChannel) -> None:
    channel_id = data.channel.channel_id
    if tx.get(CHANNEL, str(channel_id)) is not None:
        raise CommunicationTransitionError(
            "reduce_communication: duplicate channel creation; "
            f"channel_id={channel_id!r}"
        )
    tx.put(ChannelProjection(definition=data.channel, created_at=data.occurred_at))
    state_communication(
        tx,
        data.message_id,
        CHANNEL_CREATED,
        ChannelCreated(channel=data.channel),
        at=data.occurred_at,
    )


def rename_channel(tx: ContextTransaction, data: RenameChannel) -> None:
    channel = _open_channel(tx, data.channel_id, "decide_rename_channel")
    definition = channel.definition.model_copy(update={"name": data.name})
    tx.put(channel.model_copy(update={"definition": definition}))
    state_communication(
        tx,
        data.message_id,
        CHANNEL_RENAMED,
        ChannelRenamed(channel_id=data.channel_id, name=data.name),
        at=data.occurred_at,
    )


def close_channel(tx: ContextTransaction, data: CloseChannel) -> None:
    channel = _open_channel(tx, data.channel_id, "decide_close_channel")
    _remove_members(
        tx,
        tx.where(MEMBERSHIP, "channel", str(data.channel_id)),
        data.membership_message_ids,
        location="decide_close_channel",
        at=data.occurred_at,
    )
    tx.put(channel.model_copy(update={"is_open": False}))
    state_communication(
        tx,
        data.message_id,
        CHANNEL_CLOSED,
        ChannelClosed(channel_id=data.channel_id),
        at=data.occurred_at,
    )


def add_member(tx: ContextTransaction, data: AddChannelMember) -> None:
    channel = channel_row(tx, data.channel_id)
    endpoint_row(tx, data.endpoint_id)
    if not channel.is_open:
        raise CommunicationTransitionError(
            "reduce_communication: membership requires open channel; "
            f"channel_id={data.channel_id!r}"
        )
    if is_member(tx, data.channel_id, data.endpoint_id):
        raise CommunicationTransitionError(
            "reduce_communication: duplicate membership; "
            f"channel_id={data.channel_id!r} endpoint_id={data.endpoint_id!r}"
        )
    tx.put(ChannelMembership(channel_id=data.channel_id, endpoint_id=data.endpoint_id))
    state_communication(
        tx,
        data.message_id,
        MEMBER_ADDED,
        MemberAdded(channel_id=data.channel_id, endpoint_id=data.endpoint_id),
        at=data.occurred_at,
    )


def remove_member(tx: ContextTransaction, data: RemoveChannelMember) -> None:
    member = tx.get(MEMBERSHIP, str(data.channel_id), str(data.endpoint_id))
    if member is None:
        raise CommunicationTransitionError(
            "reduce_communication: membership does not exist; "
            f"channel_id={data.channel_id!r} endpoint_id={data.endpoint_id!r}"
        )
    _remove_members(
        tx,
        (member,),
        (data.message_id,),
        location="decide_remove_member",
        at=data.occurred_at,
    )


def advance_read_cursor(tx: ContextTransaction, data: AdvanceChannelReadCursor) -> None:
    """Move a reader's cursor forward; a request behind it leaves it in place."""

    location = "effective_channel_read_cursor_target"
    if not is_member(tx, data.channel_id, data.reader_endpoint_id):
        raise CommunicationTransitionError(
            f"{location}: channel cursor reader membership required; "
            f"channel_id={data.channel_id!r} "
            f"reader_endpoint_id={data.reader_endpoint_id!r}"
        )
    target = message_row(tx, data.through_message_id)
    if target.channel_id != data.channel_id:
        raise CommunicationTransitionError(
            f"{location}: channel cursor target belongs to another channel; "
            f"target_channel_id={target.channel_id!r} channel_id={data.channel_id!r}"
        )
    cursor = tx.get(READ_CURSOR, str(data.channel_id), str(data.reader_endpoint_id))
    order = _message_number(tx, target)
    if cursor is None or order >= cursor.through_index:
        cursor = ChannelReadCursor(
            channel_id=data.channel_id,
            reader_endpoint_id=data.reader_endpoint_id,
            through_message_id=target.message_id,
            through_index=order,
        )
        tx.put(cursor)
    state_communication(
        tx,
        data.message_id,
        READ_CURSOR_ADVANCED,
        ReadCursorAdvanced(
            channel_id=data.channel_id,
            reader_endpoint_id=data.reader_endpoint_id,
            through_message_id=cursor.through_message_id,
        ),
        at=data.occurred_at,
    )


def _message_number(tx: ContextTransaction, message: PostedCommunicationMessage) -> int:
    """The number of a Message's row, read back from the newest of its Channel.

    A reader catches up with what is new, so few rows are read.
    """

    before: int | None = None
    while True:
        page = tx.page(
            MESSAGE,
            RowPage(
                lookup=("channel", str(message.channel_id)),
                before=before,
                limit=_CURSOR_PAGE,
                newest_first=True,
            ),
        )
        for number, held in page:
            if held.message_id == message.message_id:
                return number
            before = number


def _open_channel(
    tx: ContextTransaction, channel_id: ChannelId, location: str
) -> ChannelProjection:
    channel = channel_row(tx, channel_id)
    if not channel.is_open:
        raise ValueError(f"{location}: channel must be open; channel_id={channel_id!r}")
    return channel


def _remove_members(
    tx: ContextTransaction,
    members: tuple[ChannelMembership, ...],
    message_ids: tuple[MessageId, ...],
    *,
    location: str,
    at: OccurredAt,
) -> None:
    if len(message_ids) != len(members) or len(set(message_ids)) != len(members):
        raise ValueError(
            f"{location}: expected one unique MessageId per membership removal; "
            f"expected={len(members)} received={len(message_ids)} "
            f"message_ids={message_ids!r}"
        )
    tx.delete(*members)
    for member, message_id in zip(members, message_ids, strict=True):
        state_communication(
            tx,
            message_id,
            MEMBER_REMOVED,
            MemberRemoved(channel_id=member.channel_id, endpoint_id=member.endpoint_id),
            at=at,
        )


def open_own_channels(tx: ContextTransaction, data: OpenContext) -> None:
    """Give a new Context its conversations: one with the person, one with its parent."""

    context_id, own = data.context_id, data.initial_responsible
    if own.context_id != context_id:
        raise ContextCommandRefused(
            "Initial responsible endpoint belongs to another Context"
        )
    parent, parent_id = data.parent_endpoint, tx.context.parent_context_id
    if (parent is None) != (parent_id is None):
        raise ContextCommandRefused(
            "Parent communication descriptor is required exactly for a child Context"
        )
    if parent is not None and parent.context_id != parent_id:
        raise ContextCommandRefused(
            "Parent communication descriptor names another Context"
        )
    dashboard = ImEndpointDescriptor(
        kind=EndpointKind.IM,
        platform=DASHBOARD_PLATFORM,
        connection=DASHBOARD_CONNECTION,
        session=str(context_id),
        name="Operator",
        owner_context_id=context_id,
        profile_id=None,
        profile_owner=None,
    )
    command_id = derive_downstream_command_id(
        data.message_id, CommandName("communication.open_context")
    )
    fact_ids = (derive_message_id(command_id, ordinal) for ordinal in count())
    at, own_id = data.occurred_at, context_endpoint_id(context_id)

    def register(endpoint_id: EndpointId, descriptor: EndpointDescriptor) -> None:
        register_endpoint(
            tx,
            RegisterEndpoint(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id, descriptor=descriptor
                ),
                message_id=next(fact_ids),
                occurred_at=at,
            ),
        )

    def converse(channel_id: ChannelId, name: str, other: EndpointId) -> None:
        create_channel(
            tx,
            CreateChannel(
                channel=ChannelDefinition(
                    channel_id=channel_id, name=ChannelName(name)
                ),
                message_id=next(fact_ids),
                occurred_at=at,
            ),
        )
        for member in (own_id, other):
            add_member(
                tx,
                AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=member,
                    message_id=next(fact_ids),
                    occurred_at=at,
                ),
            )

    register(own_id, own)
    if parent is not None:
        other = context_endpoint_id(parent.context_id)
        register(other, parent)
        converse(
            parent_context_channel_id(context_id, parent.context_id),
            "Parent conversation",
            other,
        )
    register(dashboard_endpoint_id(context_id), dashboard)
    converse(
        operator_channel_id(context_id),
        "Conversation",
        dashboard_endpoint_id(context_id),
    )


CHANNEL_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    REGISTER_ENDPOINT: row_command(RegisterEndpoint, register_endpoint),
    REMOVE_ENDPOINT: row_command(RemoveEndpoint, remove_endpoint),
    CREATE_CHANNEL: row_command(CreateChannel, create_channel),
    RENAME_CHANNEL: row_command(RenameChannel, rename_channel),
    CLOSE_CHANNEL: row_command(CloseChannel, close_channel),
    ADD_MEMBER: row_command(AddChannelMember, add_member),
    REMOVE_MEMBER: row_command(RemoveChannelMember, remove_member),
    ADVANCE_READ_CURSOR: row_command(AdvanceChannelReadCursor, advance_read_cursor),
}


__all__ = [
    "CHANNEL_COMMANDS",
    "add_member",
    "channel_members",
    "channel_row",
    "create_channel",
    "endpoint_row",
    "is_member",
    "message_row",
    "open_own_channels",
    "register_endpoint",
    "state_communication",
]
