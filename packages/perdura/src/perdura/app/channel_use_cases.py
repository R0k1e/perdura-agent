"""Authorized native Context conversations over the canonical Actor log."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

import anyio
from perdura.abi.execution.run_inbox_delivery import (
    InputClaimKind,
    RunInboxDeliveryPhase,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import (
    AgentChannelInteractionRequestData,
    AgentChannelMessageView,
    ChannelAttachmentView,
    ChannelInferenceInboxDeliveryPhase,
    ChannelInferenceInboxDeliveryView,
    ChannelInteractionDecisionData,
    ChannelInteractionRequestData,
    ChannelMediaMessageData,
    ChannelMessageMeta,
    ChannelMessageOriginView,
    ChannelMessageReplyParentView,
    ChannelMessageReplySummaryView,
    ChannelMessageView,
    ChannelReplyThreadPage,
    ChannelSenderIdentity,
    ChannelTextMessageData,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.channel_changes import changed_messages
from perdura.app.channel_views import (
    addressable_channel_message_data,
    addressable_channel_message_meta,
    channel_list,
    channel_reader,
    message_views,
    sender_identity,
)
from perdura.app.code_run_facts import require_inference
from perdura.app.context_actor_access import (
    ContextChangeSubscription,
    ContextLogAdvanceSubscription,
)
from perdura.app.context_row_reads import OperatorRowReads
from perdura.app.dashboard_projection_families import families_for_message_names
from perdura.app.interaction_use_cases import (
    agent_interaction_request_lifecycle,
    interaction_request_lifecycle,
)
from perdura.app.reclaimed_workspace_reopening import (
    OperatorWorkspaceSenders,
    deliver_to_workspace,
    reaching,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.stored_message_views import (
    holding,
)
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
from perdura.kernel.communication.interaction_commands import approval_still_applies
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ChannelName,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    CommunicationQueryError,
)
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
)
from perdura.kernel.communication.reply_queries import (
    reply_descendant_counts,
    stored_reply_counts,
    stored_reply_thread,
)
from perdura.kernel.communication.stored_messages import (
    StoredMessageReads,
)
from perdura.kernel.communication.transform import (
    project_agent_interaction_request,
    projected_attachments,
)
from perdura.kernel.context.code_run_definitions import (
    InferenceEnded,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    InferenceAdmission,
    InferenceContextFull,
    InferencePhase,
    code_run_public_execution_id,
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
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.inbox.inputs import conversation_input, inbox_id
from perdura.kernel.inbox.models import RunDelivery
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
    OperationId,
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


def _message_origin(
    state: ContextState, message: PostedCommunicationMessage
) -> ChannelMessageOriginView | None:
    if message.code_run_id is not None:
        record = state.code_runs.record(CodeRunId(message.code_run_id))
        return ChannelMessageOriginView(
            context_id=state.record.context_id,
            inference_id=None
            if record is None
            else code_run_public_execution_id(record),
            code_run_id=message.code_run_id,
        )
    if message.origin is None:
        return None
    return ChannelMessageOriginView(
        context_id=message.origin.context_id,
        inference_id=InferenceAddress(str(message.origin.run_id)),
        code_run_id=str(message.origin.step_id),
    )


def _inference_in_flight_at_arrival(
    state: ContextState, message: PostedCommunicationMessage
) -> InferenceAdmission | None:
    """The native Inference that ran when a Message arrived, if one did.

    Inferences run one at a time in admission order, so it is the first one
    admitted before the Message that had not ended. An Inference the Message
    itself started or was handed to is its reader, not the one it arrived
    beside.
    """

    arrived = message.occurred_at
    input_id = inbox_id(state, message.message_id)
    for admission in state.code_runs.admissions:
        lifecycle = admission.lifecycle
        if (
            lifecycle is None
            or admission.maintenance
            or (lifecycle.settled_at is not None and lifecycle.settled_at < arrived)
            or input_id
            in {
                inbox_id(state, admission.origin.input_message_id),
                *admission.additional_input_ids,
            }
        ):
            continue
        # What the Message set off, such as the firing of a subscription it
        # matched, is admitted at its time or later.
        return admission if admission.admitted_at < arrived else None
    return None


def _reading_inference(
    state: ContextState, message_id: MessageId, deliveries: Sequence[RunDelivery]
) -> InferenceAddress | None:
    """The Inference opened for a Message it then read, if one was.

    It consumes the Message for every Inference the Message was delivered to.
    """

    for delivery in deliveries:
        if not delivery.read:
            continue
        admission = require_inference(state, delivery.run_id)
        origin = admission.communication_origin
        input_id = (
            admission.origin.input_message_id if origin is None else origin.message_id
        )
        if (
            admission.lifecycle is not None
            and admission.lifecycle.phase is InferencePhase.SUCCEEDED
            and input_id == message_id
        ):
            return inference_public_id(admission.origin)
    return None


def channel_message_view(
    message: PostedCommunicationMessage,
    *,
    state: ContextState,
    reply_counts: Mapping[MessageId, int] | None = None,
) -> ChannelMessageView:
    """One Message as a Channel shows it.

    `reply_counts` are its Channel's reply counts; a complete state derives
    them itself, and a current view is given them from the store.
    """
    sender = endpoint_identity(state, message.sender_endpoint_id)
    parent = (
        None
        if message.reply_to is None
        else state.communication.posted_message(message.reply_to)
    )
    reply_parent = (
        None
        if parent is None
        else ChannelMessageReplyParentView(
            message_id=parent.message_id,
            sender_identity=endpoint_identity(state, parent.sender_endpoint_id),
            preview=message_preview_text(parent, communication=state.communication),
        )
    )
    counts = (
        reply_descendant_counts(state.communication, message.channel_id)
        if reply_counts is None
        else reply_counts
    )
    content = message.content
    if isinstance(content, TextMessageContent):
        data = ChannelTextMessageData(text=content.text)
    elif isinstance(content, MediaMessageContent):
        data = ChannelMediaMessageData(
            caption=content.caption, media_type=content.media_type
        )
    elif isinstance(content, InteractionResponseContent):
        data = ChannelInteractionDecisionData(
            response=content.response,
            answered_by_policy=content.answered_by_policy,
        )
    elif isinstance(content, InteractionRequestContent):
        # The request's exact owner is retained even when it belongs to another Context.
        admission = (
            state.code_runs.inference_for_public_id(content.run_id)
            if content.run_id is not None
            and content.context_id == state.record.context_id
            else None
        )
        data = ChannelInteractionRequestData(
            context_id=content.context_id,
            inference_id=None
            if content.run_id is None
            else InferenceAddress(str(content.run_id)),
            subscription_id=content.subscription_id,
            request=content.request,
            lifecycle=interaction_request_lifecycle(
                communication=state.communication,
                operations=state.current_operations,
                request_message_id=message.message_id,
                owning_run_phase=RunPhase(admission.lifecycle.phase.value)
                if admission is not None and admission.lifecycle is not None
                else None,
                owned_without_run=content.run_id is None,
                applies=content.context_id != state.record.context_id
                or approval_still_applies(state, content, message.message_id),
            ),
        )
    else:
        raise ValueError("Unsupported communication content")
    received = conversation_input(state, inbox_id(state, message.message_id))
    recorded = () if received is None else received.run_deliveries
    reading = _reading_inference(state, message.message_id, recorded)
    # A Run's read is its delivery's phase, not a claim of the input.
    claimed_by = (
        None
        if received is None
        or (
            received.claimed_by is not None
            and received.claimed_by.kind is InputClaimKind.RUN
        )
        else received.claimed_by
    )
    deliveries = []
    for delivery in recorded:
        lifecycle = require_inference(state, delivery.run_id).lifecycle
        inference_failed = (
            lifecycle is not None and lifecycle.phase is InferencePhase.FAILED
        )
        # A claim consumes the Message without an Inference, so the delivery one
        # ended without reading stays recorded as pending.
        claim = claimed_by if delivery.phase is RunInboxDeliveryPhase.PENDING else None
        deliveries.append(
            ChannelInferenceInboxDeliveryView(
                context_id=state.record.context_id,
                inference_id=InferenceAddress(str(delivery.run_id)),
                phase=ChannelInferenceInboxDeliveryPhase(delivery.phase.value)
                if claim is None
                else ChannelInferenceInboxDeliveryPhase.CONSUMED,
                read_by_inference_id=reading or InferenceAddress(str(delivery.run_id))
                if delivery.read
                else None,
                claimed_by=claim,
                inference_failed=inference_failed,
            )
        )
    holder = (
        state.code_runs.inference_admission(OperationId(claimed_by.consumer_id))
        if claimed_by is not None and claimed_by.kind is InputClaimKind.INFERENCE
        else None
    )
    witness = (
        None
        if recorded or received is None
        else _inference_in_flight_at_arrival(state, message)
    )
    if witness is not None and witness.lifecycle is not None:
        # A native Inference keeps no inbox: the Message waits beside the one
        # in flight until a consumer takes it.
        deliveries.append(
            ChannelInferenceInboxDeliveryView(
                context_id=state.record.context_id,
                inference_id=inference_public_id(witness.origin),
                phase=ChannelInferenceInboxDeliveryPhase.PENDING
                if claimed_by is None
                else ChannelInferenceInboxDeliveryPhase.CONSUMED,
                read_by_inference_id=None
                if holder is None
                else inference_public_id(holder.origin),
                claimed_by=None if holder is not None else claimed_by,
                inference_failed=witness.lifecycle.phase is InferencePhase.FAILED,
            )
        )
    # Every Inference that read the Message: the one it started, each one it
    # was handed on to after an Inference failed, and the one holding it now.
    readers = list(
        state.code_runs.admissions_reading(inbox_id(state, message.message_id))
    )
    if holder is not None and holder not in readers:
        readers.append(holder)
    for admission in readers:
        if admission.lifecycle is not None and all(
            delivery.inference_id != inference_public_id(admission.origin)
            for delivery in deliveries
        ):
            deliveries.append(
                ChannelInferenceInboxDeliveryView(
                    context_id=state.record.context_id,
                    inference_id=inference_public_id(admission.origin),
                    phase=ChannelInferenceInboxDeliveryPhase.CONSUMED,
                    read_by_inference_id=inference_public_id(admission.origin),
                    inference_failed=admission.lifecycle.phase is InferencePhase.FAILED,
                )
            )
    attachments = []
    for attachment in message.attachments:
        resource = state.resources.require(attachment.resource_id)
        attachments.append(
            ChannelAttachmentView(
                resource_id=attachment.resource_id,
                name=attachment.name,
                media_type=resource.media_type,
            )
        )
    return ChannelMessageView(
        message_id=message.message_id,
        observation_position=state.log_position,
        channel=message.channel_id,
        meta=ChannelMessageMeta(
            name="communication.message_posted",
            sender_endpoint_id=sender.endpoint_id,
            sender_name=sender.display_name,
            sender_is_user=sender.is_user,
            sender_identity=sender,
            origin=_message_origin(state, message),
            reply_parent=reply_parent,
            reply_summary=ChannelMessageReplySummaryView(
                reply_count=counts[message.message_id]
            )
            if message.message_id in counts
            else None,
        ),
        data=data,
        attachments=attachments,
        inference_inbox_deliveries=deliveries,
        created_at=float(message.occurred_at),
    )


def agent_channel_message_view(
    message: PostedCommunicationMessage,
    *,
    state: ContextState,
    private_root: Path,
    reply_counts: Mapping[MessageId, int] | None = None,
) -> AgentChannelMessageView:
    view = channel_message_view(message, state=state, reply_counts=reply_counts)
    content = message.content
    data = (
        AgentChannelInteractionRequestData(
            context_id=content.context_id,
            request=project_agent_interaction_request(content),
            lifecycle=agent_interaction_request_lifecycle(
                content=content, lifecycle=view.data.lifecycle
            ),
        )
        if isinstance(content, InteractionRequestContent)
        and isinstance(view.data, ChannelInteractionRequestData)
        else addressable_channel_message_data(view.data)
    )
    return AgentChannelMessageView(
        message_id=view.message_id,
        channel=view.channel,
        meta=addressable_channel_message_meta(view.meta),
        data=data,
        attachments=list(
            projected_attachments(message.attachments, private_root=private_root)
        ),
        created_at=view.created_at,
    )


@dataclass(frozen=True, slots=True)
class StoredChannelSlice:
    """Messages paged from the store, and the view that shows them."""

    messages: tuple[PostedCommunicationMessage, ...]
    viewed: ContextState
    reply_counts: Mapping[MessageId, int]
    has_more: bool
    next_cursor: MessageId | None


@dataclass(frozen=True, slots=True)
class StoredThreadSlice:
    """One reply thread paged from the store, and the view that shows it."""

    root: PostedCommunicationMessage
    replies: tuple[PostedCommunicationMessage, ...]
    viewed: ContextState
    reply_counts: Mapping[MessageId, int]
    has_more: bool
    next_cursor: MessageId | None


async def stored_channel_slice(
    reads: StoredMessageReads,
    state: ContextState,
    channel_id: ChannelId,
    *,
    limit: int,
    cursor: MessageId | None,
    sender: EndpointId | None = None,
    kind: MessageContentKind | None = None,
) -> StoredChannelSlice:
    """`messages_for_channel` paged from the store, newest first.

    It reads one Message past the page to say whether more exist.
    """

    if limit < 1:
        raise CommunicationQueryError(
            "messages_for_channel: limit must be positive; "
            f"channel_id={channel_id!r} limit={limit}"
        )
    before = None
    if cursor is not None:
        found = (await reads.by_id((cursor,))).get(cursor)
        if found is None:
            raise CommunicationQueryError(
                "messages_for_channel: cursor Message does not exist; "
                f"message_id={cursor!r} message_count={reads.through}"
            )
        if found.message.channel_id != channel_id:
            raise CommunicationQueryError(
                "messages_for_channel: cursor Message belongs to another Channel; "
                f"channel_id={channel_id!r} cursor_message_id={cursor!r} "
                f"cursor_channel_id={found.message.channel_id!r}"
            )
        before = found.order
    candidates = await reads.channel_page(
        channel_id, before=before, limit=limit + 1, sender=sender, kind=kind
    )
    selected = candidates[:limit]
    has_more = len(candidates) > limit
    return StoredChannelSlice(
        messages=tuple(stored.message for stored in selected),
        viewed=await holding(reads, state, selected),
        reply_counts=stored_reply_counts(await reads.reply_edges(channel_id)),
        has_more=has_more,
        next_cursor=selected[-1].message.message_id if has_more else None,
    )


async def stored_thread_slice(
    reads: StoredMessageReads,
    state: ContextState,
    channel_id: ChannelId,
    anchor: MessageId,
    *,
    limit: int,
    cursor: MessageId | None,
) -> StoredThreadSlice:
    """`reply_thread_for_channel` from the Channel's stored reply edges."""

    selected = (await reads.by_id((anchor,))).get(anchor)
    if selected is None:
        raise CommunicationQueryError(
            "reply_thread_for_channel: anchor Message does not exist; "
            f"channel_id={channel_id!r} anchor={anchor!r}"
        )
    if selected.message.channel_id != channel_id:
        raise CommunicationQueryError(
            "reply_thread_for_channel: anchor Message belongs to another Channel; "
            f"channel_id={channel_id!r} anchor={anchor!r} "
            f"anchor_channel_id={selected.message.channel_id!r}"
        )
    edges = await reads.reply_edges(channel_id)
    thread = stored_reply_thread(edges, anchor, limit=limit, cursor=cursor)
    bodies = await reads.by_id((thread.root, *thread.replies))
    return StoredThreadSlice(
        root=bodies[thread.root].message,
        replies=tuple(bodies[identity].message for identity in thread.replies),
        viewed=await holding(reads, state, bodies.values()),
        reply_counts=stored_reply_counts(edges),
        has_more=thread.has_more,
        next_cursor=thread.next_cursor,
    )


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
