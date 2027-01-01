"""Native Public channels capability."""

from __future__ import annotations

from collections.abc import AsyncIterator

from perdura.sdk._generated.client_types import (
    ChannelId,
    ClientCallOptions,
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
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk._options import keyed_options, stamped_options
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class ChannelAPI:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list_channels(
        self, context_id: ContextId
    ) -> Result[ChannelListResponse, RemoteFailure]:
        return await self._backend.list_channels(
            context_id, call_options=stamped_options(self._options)
        )

    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MessageRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[MessageReceipt, RemoteFailure]:
        return await self._backend.send_message(
            context_id,
            channel_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def list_messages(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        limit: int = 200,
        cursor: str | None = None,
        sender: str | None = None,
        kind: str | None = None,
    ) -> Result[ChannelMessagePage, RemoteFailure]:
        return await self._backend.list_messages(
            context_id,
            channel_id,
            limit,
            cursor,
            sender,
            kind,
            call_options=stamped_options(self._options),
        )

    async def get_reply_thread(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        anchor: str,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Result[ChannelReplyThreadPage, RemoteFailure]:
        return await self._backend.reply_thread(
            context_id,
            channel_id,
            anchor,
            limit,
            cursor,
            call_options=stamped_options(self._options),
        )

    async def rename_channel(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: RenameChannelRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[Channel, RemoteFailure]:
        return await self._backend.rename_channel(
            context_id,
            channel_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def mark_channel_seen(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MarkChannelSeenRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ChannelSeen, RemoteFailure]:
        return await self._backend.mark_seen(
            context_id,
            channel_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[ChannelEvent], RemoteFailure]:
        return await self._backend.open_channel_stream(
            context_id,
            channel_id,
            after_cursor=after_cursor,
            call_options=stamped_options(self._options),
        )
