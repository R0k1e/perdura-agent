"""Native Public channels capability."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from perdura.sdk._generated.client_types import (
    ChannelId,
    IdempotencyKey,
    MessageLogCursor,
)
from perdura.sdk._generated.models import (
    Channel,
    ChannelEvent,
    ChannelListResponse,
    ChannelMessagePage,
    ChannelReplyThreadPage,
    ChannelSeen,
    ContextId,
    MarkChannelSeenRequest,
    MessageReceipt,
    MessageRequest,
    RenameChannelRequest,
)
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class ChannelAPI(Protocol):
    async def list_channels(
        self, context_id: ContextId
    ) -> Result[ChannelListResponse, RemoteFailure]: ...
    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MessageRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[MessageReceipt, RemoteFailure]: ...
    async def list_messages(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        limit: int = 200,
        cursor: str | None = None,
        sender: str | None = None,
        kind: str | None = None,
    ) -> Result[ChannelMessagePage, RemoteFailure]: ...
    async def get_reply_thread(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        anchor: str,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Result[ChannelReplyThreadPage, RemoteFailure]: ...
    async def rename_channel(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: RenameChannelRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[Channel, RemoteFailure]: ...
    async def mark_channel_seen(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MarkChannelSeenRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ChannelSeen, RemoteFailure]: ...
    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[ChannelEvent], RemoteFailure]: ...
