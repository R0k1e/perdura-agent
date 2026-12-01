"""Dashboard deliveries: the messages Agents sent the person, across Contexts."""

from __future__ import annotations

from perdura.primitive.identities import ChannelId, ContextId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict, Field


class _DeliveryView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DashboardDeliveryView(_DeliveryView):
    """One message an Agent sent the Dashboard reader.

    `unread` is the existing Channel read cursor's answer; the item stores no
    state of its own.
    """

    context_id: ContextId
    channel_id: ChannelId
    message_id: MessageId
    occurred_at: OccurredAt
    excerpt: str
    unread: bool


class DashboardDeliveryPage(_DeliveryView):
    """One page of deliveries: unread first, then the period's, newest first.

    `unread_count` is current and ignores the period. `period_count` counts every
    delivery, read or not, recorded inside the requested period. `incomplete` is
    set when a Context holds older deliveries than its bounded read examined or
    a Context could not be read, so neither count is then a complete total.
    """

    observed_at: OccurredAt
    items: tuple[DashboardDeliveryView, ...]
    unread_count: int = Field(ge=0)
    period_count: int = Field(ge=0)
    incomplete: bool
    next_cursor: str | None = None
