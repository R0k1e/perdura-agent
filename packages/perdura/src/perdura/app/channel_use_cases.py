"""Authorized native Context conversations over the canonical Actor log."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from contextlib import AbstractAsyncContextManager
from functools import partial
from typing import Protocol

import anyio
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import (
    ChannelMessageView,
    ChannelReplyThreadPage,
    ChannelSenderIdentity,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.channel_changes import changed_messages
from perdura.app.channel_views import (
    channel_list,
    channel_reader,
    message_views,
    sender_identity,
)
from perdura.app.context_actor_access import (
    ContextChangeSubscription,
    ContextLogAdvanceSubscription,
)
from perdura.app.context_row_reads import OperatorRowReads
from perdura.app.dashboard_projection_families import families_for_message_names
from perdura.app.reclaimed_workspace_reopening import (
    OperatorWorkspaceSenders,
    deliver_to_workspace,
    reaching,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.contracts.dashboard.projection import (
    DashboardProjectionEvent,
    DashboardProjectionEventKind,
    DashboardQueryFamily,
)
from perdura.contracts.messaging.channels import (
    ChannelEvent,
    ChannelEventKind,
    ChannelMessagePage,
)
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    decode_message_log_checkpoint,
    decode_message_log_cursor,
    encode_message_log_cursor,
)
from perdura.contracts.public.channels.commands import (
    ChannelSeen,
    MarkChannelSeenRequest,
    MessageReceipt,
    MessageRequest,
)
from perdura.contracts.public.channels.views import (
    Channel,
)
from perdura.kernel.actor.log_advance import ContextChanges
from perdura.kernel.communication.attention_queries import (
    CommunicationAttentionSummary,
    attention_by_channel,
)
from perdura.kernel.communication.channel_commands import RENAME_CHANNEL, RenameChannel
from perdura.kernel.communication.channel_reads import channel_messages, reply_thread
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ChannelName,
    ImEndpointDescriptor,
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
)
from perdura.kernel.context.code_run_definitions import (
    InferenceEnded,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import (
    InferenceContextFull,
    inference_public_id,
)
from perdura.kernel.context.inference_admission import (
    InferenceAdmitted,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import READ_CURSOR
from perdura.kernel.context.state import (
    ContextState,
)
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogClosed,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.run.change_names import projected_change_names
from perdura.kernel.run.messages import (
    RunChanged,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
)
from returns.result import Result

_STREAM_KEEPALIVE_INTERVAL_SECONDS = 15.0
# A busy Run advances its log several times a second; a stream reader receives
# what arrives inside one window after a change as one following change.
_CHANGE_COALESCE_SECONDS = 1.0


def _message_inference(message: Message) -> InferenceAddress | None:
    """The Inference this Message started, settled or moved."""

    payload = message.data
    if isinstance(payload, InferenceAdmitted):
        return inference_public_id(payload.admission.origin)
    if isinstance(payload, (RunStarted, StepExitRecorded)):
        return InferenceAddress(str(payload.run_id))
    if isinstance(payload, RunChanged):
        return InferenceAddress(str(payload.run.invocation.run_id))
    if isinstance(payload, StepStarted):
        return InferenceAddress(str(payload.step.run_id))
    if isinstance(payload, InferenceEnded) and payload.inference_origin is not None:
        return inference_public_id(payload.inference_origin)
    if isinstance(payload, (InferenceRequestRecorded, InferenceContextFull)):
        return inference_public_id(payload.inference_origin)
    return None


def _merged_context_change(
    context_id: ContextId, page: MessageLogPage
) -> DashboardProjectionEvent:
    """One change for the Messages read together.

    Families are the union of what each Message changes; an Inference identity
    is stated only when every merged Message names that same one.
    """

    inference_ids: set[InferenceAddress | None] = set()
    names = []
    for _, _, message in page:
        inference_ids.add(_message_inference(message))
        names.append(message.meta.name)
        scoped = projected_change_names(message)
        if scoped:
            inference_ids.add(None)
            names.extend(scoped)
    inference_id = next(iter(inference_ids)) if len(inference_ids) == 1 else None
    families = families_for_message_names(names)
    return DashboardProjectionEvent(
        kind=DashboardProjectionEventKind.CHANGED,
        context_id=context_id,
        inference_id=inference_id,
        families=families,
        cursor=encode_message_log_cursor(page[-1][0], context_id=context_id),
    )


class ContextCommunicationRuntime(OperatorRowReads, Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    async def current(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow: ...
    async def require_context_access_held(self, context_id: ContextId) -> None: ...
    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    def command_time(self) -> OccurredAt: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...
    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage: ...
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...
    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...
    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextNow
    ) -> tuple[PostedCommunicationMessage, ...]: ...
    def subscribe_changes(self) -> ContextChangeSubscription: ...
    def invalidate_backend(self) -> None: ...
    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory: ...
    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService: ...


def reader_endpoints(state: ContextState) -> frozenset[EndpointId]:
    return frozenset(
        endpoint.endpoint.endpoint_id
        for endpoint in state.communication.endpoints
        if isinstance(endpoint.endpoint.descriptor, ImEndpointDescriptor)
        and endpoint.endpoint.descriptor.platform == "dashboard"
        and endpoint.endpoint.descriptor.owner_context_id == state.record.context_id
    )


def reader_channel_ids(state: ContextState) -> frozenset[ChannelId]:
    """The Channels the Dashboard shows: those its reader Endpoint is in."""

    readers = reader_endpoints(state)
    return frozenset(
        projection.definition.channel_id
        for projection in state.communication.channels
        if any(
            state.communication.is_member(projection.definition.channel_id, reader)
            for reader in readers
        )
    )


def channel_attention(
    state: ContextState, pending: tuple[PostedCommunicationMessage, ...]
) -> Mapping[ChannelId, CommunicationAttentionSummary]:
    """The operator's attention per Channel; `pending` is the requests still answerable."""

    pending_ids = frozenset(message.message_id for message in pending)
    unanswerable = frozenset(
        (message.content.context_id, message.content.run_id)
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and message.content.run_id is not None
        and message.message_id not in pending_ids
    )
    return attention_by_channel(
        state.communication, reader_endpoints(state), unanswerable_runs=unanswerable
    )


def endpoint_identity(
    state: ContextState, endpoint_id: EndpointId
) -> ChannelSenderIdentity:
    return sender_identity(state.communication.endpoint(endpoint_id).endpoint)


class ChannelUseCases:
    def __init__(
        self,
        runtime: ContextCommunicationRuntime,
        *,
        reopen_reclaimed: OperatorWorkspaceSenders | None = None,
    ) -> None:
        self._runtime = runtime
        self._reopen_reclaimed = reopen_reclaimed
        self._backend_revision = 0

    def invalidate_backend(self) -> None:
        self._backend_revision += 1
        self._runtime.invalidate_backend()

    async def _channels(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> list[Channel]:
        # A card shown here can ask for another Context, whose rows judge it.
        cards = await self._runtime.pending_requests(
            call, await self._runtime.current(call, context_id)
        )
        pending = frozenset(card.message_id for card in cards)
        return await self._runtime.read(
            call, context_id, partial(channel_list, pending=pending)
        )

    async def list_channels(
        self, context_id: ContextId, *, call_context: BoundaryCallContext
    ) -> Result[list[Channel], BoundaryError]:
        async def execute() -> list[Channel]:
            return await self._channels(call_context, context_id)

        return await boundary_result(execute)

    async def list_messages(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        limit: int = 200,
        cursor: MessageId | None = None,
        sender: EndpointId | None = None,
        kind: str | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[ChannelMessagePage, BoundaryError]:
        def page(rows: ContextRows) -> ChannelMessagePage:
            channel_reader(rows, channel_id)
            found = channel_messages(
                rows,
                channel_id,
                limit=limit,
                cursor=cursor,
                sender=sender,
                kind=None if kind is None else MessageContentKind(kind),
            )
            return ChannelMessagePage(
                messages=message_views(rows, found.messages),
                has_more=found.has_more,
                next_cursor=found.next_cursor,
                stream_cursor=encode_message_log_cursor(
                    rows.position, context_id=context_id, channel_id=channel_id
                ),
            )

        async def execute() -> ChannelMessagePage:
            return await self._runtime.read(call_context, context_id, page)

        return await boundary_result(execute)

    async def get_reply_thread(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        anchor: MessageId,
        limit: int = 50,
        cursor: MessageId | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[ChannelReplyThreadPage, BoundaryError]:
        def page(rows: ContextRows) -> ChannelReplyThreadPage:
            channel_reader(rows, channel_id)
            thread = reply_thread(rows, channel_id, anchor, limit=limit, cursor=cursor)
            root, *replies = message_views(
                rows, (thread.root, *thread.replies.messages)
            )
            return ChannelReplyThreadPage(
                root=root,
                replies=replies,
                has_more=thread.replies.has_more,
                next_cursor=thread.replies.next_cursor,
            )

        async def execute() -> ChannelReplyThreadPage:
            return await self._runtime.read(call_context, context_id, page)

        return await boundary_result(execute)

    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MessageRequest,
        *,
        call_context: MutationCallContext,
    ) -> Result[MessageReceipt, BoundaryError]:
        async def post() -> MessageReceipt:
            sender = await self._runtime.read(
                call_context.call,
                context_id,
                partial(channel_reader, channel_id=channel_id),
            )
            await self._runtime.require_context_access_held(context_id)
            command_id = derive_ingress_command_id(
                call_context.idempotency_key, POST_MESSAGE
            )
            message_id = derive_message_id(command_id, 0)
            await self._runtime.submit(
                call_context,
                context_id,
                Command(
                    command_id=command_id,
                    name=POST_MESSAGE,
                    data=PostCommunicationMessage(
                        channel_id=channel_id,
                        sender_endpoint_id=sender,
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT, text=request.message
                        ),
                        attachments=request.attachments,
                        message_id=message_id,
                        occurred_at=self._runtime.command_time(),
                        reply_to=request.reply_to_message_id,
                        origin=None,
                    ),
                ),
            )
            return MessageReceipt(message_id=message_id)

        async def execute() -> MessageReceipt:
            return await deliver_to_workspace(
                self._runtime.hold,
                None
                if self._reopen_reclaimed is None
                else self._reopen_reclaimed.sender(call_context),
                lambda: reaching(None, context_id),
                lambda _admitted, _restored: post(),
            )

        return await boundary_result(execute)

    async def rename_channel(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        name: str,
        *,
        call_context: MutationCallContext,
    ) -> Result[Channel, BoundaryError]:
        async def execute() -> Channel:
            async with self._runtime.hold():
                await self._runtime.read(
                    call_context.call,
                    context_id,
                    partial(channel_reader, channel_id=channel_id),
                )
                command_id = derive_ingress_command_id(
                    call_context.idempotency_key, RENAME_CHANNEL
                )
                await self._runtime.submit(
                    call_context,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=RENAME_CHANNEL,
                        data=RenameChannel(
                            channel_id=channel_id,
                            name=ChannelName(name),
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                        ),
                    ),
                )
                return next(
                    channel
                    for channel in await self._channels(call_context.call, context_id)
                    if channel.channel_id == channel_id
                )

        return await boundary_result(execute)

    async def mark_channel_seen(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MarkChannelSeenRequest,
        *,
        call_context: MutationCallContext,
    ) -> Result[ChannelSeen, BoundaryError]:
        async def execute() -> ChannelSeen:
            async with self._runtime.hold():
                reader = await self._runtime.read(
                    call_context.call,
                    context_id,
                    partial(channel_reader, channel_id=channel_id),
                )
                command_id = derive_ingress_command_id(
                    call_context.idempotency_key, ADVANCE_READ_CURSOR
                )
                await self._runtime.submit(
                    call_context,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=ADVANCE_READ_CURSOR,
                        data=AdvanceChannelReadCursor(
                            channel_id=channel_id,
                            reader_endpoint_id=reader,
                            through_message_id=request.through_message_id,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                        ),
                    ),
                )
                cursor = await self._runtime.read(
                    call_context.call,
                    context_id,
                    lambda rows: rows.get(READ_CURSOR, str(channel_id), str(reader)),
                )
                return ChannelSeen(
                    channel_id=channel_id,
                    last_seen_info_message_id=None
                    if cursor is None
                    else cursor.through_message_id,
                )

        return await boundary_result(execute)

    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[AsyncGenerator[ChannelEvent], BoundaryError]:
        async def execute() -> AsyncGenerator[ChannelEvent]:
            newest = await self._position(call_context, context_id, channel_id)
            position, event_index = (
                (newest, None)
                if after_cursor is None
                else decode_message_log_checkpoint(
                    after_cursor, context_id=context_id, channel_id=channel_id
                )
            )
            if position > newest:
                raise ValueError("Channel cursor is ahead of its source log")
            return self._stream(
                call_context, context_id, channel_id, position, event_index
            )

        return await boundary_result(execute)

    async def _position(
        self, call: BoundaryCallContext, context_id: ContextId, channel_id: ChannelId
    ) -> LogPosition:
        """Where the Context stands, for a person who reads this Channel."""

        def position(rows: ContextRows) -> LogPosition:
            channel_reader(rows, channel_id)
            return rows.position

        return await self._runtime.read(call, context_id, position)

    async def _stream(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        channel_id: ChannelId,
        position: LogPosition,
        event_index: int | None,
    ) -> AsyncGenerator[ChannelEvent]:
        def changed(rows: ContextRows, fact: Message) -> list[ChannelMessageView]:
            channel_reader(rows, channel_id)
            return message_views(rows, changed_messages(rows, channel_id, fact))

        subscription = self._runtime.subscribe(context_id)
        try:
            cursor = (
                position if event_index is None else LogPosition(max(0, position - 1))
            )
            while True:
                await self._position(call, context_id, channel_id)
                page = await self._runtime.read_after(context_id, cursor, limit=256)
                if not page:
                    with anyio.move_on_after(
                        _STREAM_KEEPALIVE_INTERVAL_SECONDS
                    ) as timeout:
                        await subscription.receive()
                    if timeout.cancel_called:
                        yield ChannelEvent(kind=ChannelEventKind.KEEPALIVE)
                    continue
                for at, _, message in page:
                    cursor = at
                    views = await self._runtime.read(
                        call, context_id, partial(changed, fact=message)
                    )
                    for index, view in enumerate(views):
                        if (
                            at == position
                            and event_index is not None
                            and index <= event_index
                        ):
                            continue
                        yield ChannelEvent(
                            kind=ChannelEventKind.MESSAGE
                            if message.meta.name == MESSAGE_POSTED and index == 0
                            else ChannelEventKind.MESSAGE_UPDATED,
                            data=view,
                            cursor=encode_message_log_cursor(
                                at,
                                context_id=context_id,
                                channel_id=channel_id,
                                event_index=index,
                            ),
                        )
        except (anyio.EndOfStream, MessageLogClosed):
            return
        finally:
            await subscription.aclose()

    async def open_projection_stream(
        self,
        *,
        context_id: ContextId | None,
        after_cursor: MessageLogCursor | None,
        call_context: BoundaryCallContext,
    ) -> Result[AsyncGenerator[DashboardProjectionEvent], BoundaryError]:
        async def execute() -> AsyncGenerator[DashboardProjectionEvent]:
            if context_id is None:
                await self._runtime.snapshot_directory(call_context)
                if after_cursor is not None:
                    raise ValueError(
                        "Global invalidations reconnect with full_refresh, not a cross-owner cursor"
                    )
                return self._global_projection_stream(call_context)
            state = await self._runtime.current(call_context, context_id)
            position = (
                state.position
                if after_cursor is None
                else decode_message_log_cursor(after_cursor, context_id=context_id)
            )
            if position > state.position:
                raise ValueError("Projection cursor is ahead of its source log")
            return self._context_projection_stream(
                call_context, context_id, position, after_cursor is None
            )

        return await boundary_result(execute)

    async def _global_projection_stream(
        self, call: BoundaryCallContext
    ) -> AsyncGenerator[DashboardProjectionEvent]:
        subscription = self._runtime.subscribe_changes()
        backend_revision = self._backend_revision
        try:
            yield DashboardProjectionEvent(
                kind=DashboardProjectionEventKind.FULL_REFRESH,
                families=tuple(DashboardQueryFamily),
            )
            while True:
                changes = ContextChanges(frozenset())
                with anyio.move_on_after(_STREAM_KEEPALIVE_INTERVAL_SECONDS):
                    changes = await subscription.receive()
                await self._runtime.snapshot_directory(call)
                backend_changed = backend_revision != self._backend_revision
                backend_revision = self._backend_revision
                # One change per Context that advanced, so a reader can leave
                # every other Context's reads alone. A log that belongs to no
                # Context names none and concerns every Context-owned read.
                events = [
                    DashboardProjectionEvent(
                        kind=DashboardProjectionEventKind.CHANGED,
                        context_id=context_id,
                        families=families_for_message_names(
                            changes.message_names.get(context_id, ())
                        ),
                    )
                    for context_id in sorted(changes.contexts, key=str)
                ]
                if changes.unscoped:
                    events.append(
                        DashboardProjectionEvent(
                            kind=DashboardProjectionEventKind.CHANGED,
                            families=families_for_message_names(()),
                        )
                    )
                if backend_changed:
                    events.append(
                        DashboardProjectionEvent(
                            kind=DashboardProjectionEventKind.CHANGED,
                            families=(DashboardQueryFamily.BACKEND,),
                        )
                    )
                if not events:
                    yield DashboardProjectionEvent(
                        kind=DashboardProjectionEventKind.KEEPALIVE, families=()
                    )
                    continue
                for event in events:
                    yield event
                await anyio.sleep(_CHANGE_COALESCE_SECONDS)
        finally:
            await subscription.aclose()

    async def _context_projection_stream(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        position: LogPosition,
        refresh: bool,
    ) -> AsyncGenerator[DashboardProjectionEvent]:
        subscription = self._runtime.subscribe(context_id)
        cursor = position
        try:
            if refresh:
                yield DashboardProjectionEvent(
                    kind=DashboardProjectionEventKind.FULL_REFRESH,
                    context_id=context_id,
                    families=tuple(DashboardQueryFamily),
                    cursor=encode_message_log_cursor(cursor, context_id=context_id),
                )
            while True:
                await self._runtime.current(call, context_id)
                page = await self._runtime.read_after(context_id, cursor, limit=256)
                if not page:
                    with anyio.move_on_after(
                        _STREAM_KEEPALIVE_INTERVAL_SECONDS
                    ) as timeout:
                        await subscription.receive()
                    if timeout.cancel_called:
                        yield DashboardProjectionEvent(
                            kind=DashboardProjectionEventKind.KEEPALIVE,
                            context_id=context_id,
                            families=(),
                            cursor=encode_message_log_cursor(
                                cursor, context_id=context_id
                            ),
                        )
                    continue
                cursor = page[-1][0]
                yield _merged_context_change(context_id, page)
                await anyio.sleep(_CHANGE_COALESCE_SECONDS)
        finally:
            await subscription.aclose()
