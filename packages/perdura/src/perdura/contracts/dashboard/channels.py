"""A Channel as the Dashboard lists it, and what its reader has seen."""

from perdura.abi.plugin.channel import (
    ChannelLastMessageView,
)
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, MessageId
from pydantic import BaseModel, ConfigDict, Field, RootModel


class DashboardChannelParticipant(BaseModel, frozen=True):
    endpoint_id: EndpointId
    name: str
    endpoint_kind: str = ""
    transport_label: str | None = None
    context_id: ContextId | None = None
    is_user: bool = False


class DashboardChannel(BaseModel, frozen=True):
    channel_id: ChannelId
    name: str = ""
    members: list[DashboardChannelParticipant] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    member_count: int = 0
    created_at: float
    message_count: int = 0
    last_at: float | None = None
    is_default: bool = False
    source_context_ids: list[ContextId] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    # What this DashboardChannel wants from the reader, and what it last said. Derived per
    # read from the same cursor the Job-level badge is derived from, so a DashboardChannel
    # badge and that badge cannot disagree.
    unread_count: int = 0
    first_unread_message_id: MessageId | None = None
    pending_request_count: int = 0
    last_message: ChannelLastMessageView | None = None
    # Whether any Task in this DashboardChannel can still act. "Ended" is this plus the two
    # counts above, and is derived by the reader rather than stored anywhere.
    has_active_run: bool = False


class DashboardChannelListResponse(RootModel[tuple[DashboardChannel, ...]]):
    model_config = ConfigDict(frozen=True)


__all__ = (
    "DashboardChannel",
    "DashboardChannelListResponse",
    "DashboardChannelParticipant",
)


class DashboardMarkChannelSeenRequest(BaseModel, frozen=True):
    through_message_id: MessageId


class DashboardChannelSeen(BaseModel, frozen=True):
    channel_id: ChannelId
    last_seen_info_message_id: MessageId | None
