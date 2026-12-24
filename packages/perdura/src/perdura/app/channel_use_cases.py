"""Authorized native Context conversations over the canonical Actor log."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import anyio
from perdura.abi.execution.run_inbox_delivery import (
    InputClaimKind,
    RunInboxDeliveryPhase,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import (
    AddressableChannelInteractionRequestData,
    AddressableChannelMessageData,
    AddressableChannelMessageMeta,
    AddressableCommunicationOrigin,
    AgentChannelInteractionRequestData,
    AgentChannelMessageView,
    ChannelAttachmentView,
    ChannelInferenceInboxDeliveryPhase,
    ChannelInferenceInboxDeliveryView,
    ChannelInteractionDecisionData,
    ChannelInteractionRequestData,
    ChannelInteractionResponseData,
    ChannelLastMessageView,
    ChannelMediaMessageData,
    ChannelMessageData,
    ChannelMessageMeta,
    ChannelMessageOriginView,
    ChannelMessageReplyParentView,
    ChannelMessageReplySummaryView,
    ChannelMessageView,
    ChannelReplyThreadPage,
    ChannelSenderIdentity,
    ChannelTextMessageData,
)
from perdura.abi.plugin.ui import plugin_display_name
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextChangeSubscription,
    ContextLogAdvanceSubscription,
)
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
    holding_settled_inputs,
    resolving,
    stored_attention_facts,
    stored_channel_attention,
    stored_messages_source,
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
    ChannelParticipant,
)
from perdura.kernel.actor.log_advance import ContextChanges
from perdura.kernel.communication.attention_queries import (
    CommunicationAttentionSummary,
    attention_by_channel,
)
from perdura.kernel.communication.channel_commands import RENAME_CHANNEL, RenameChannel
from perdura.kernel.communication.interaction_commands import approval_still_applies
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ChannelName,
    ContextEndpointDescriptor,
    EmailEndpointDescriptor,
    ImEndpointDescriptor,
    ImportedEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.queries import (
    CommunicationQueryError,
    channel_summary,
    members_for_channel,
    messages_for_channel,
)
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
)
from perdura.kernel.communication.read_index import communication_index
from perdura.kernel.communication.reply_queries import (
    reply_descendant_counts,
    reply_thread_for_channel,
    stored_reply_counts,
    stored_reply_thread,
)
from perdura.kernel.communication.stored_messages import (
    StoredMessage,
    StoredMessageReads,
)
from perdura.kernel.communication.transform import (
    project_agent_interaction_request,
    projected_attachments,
)
from perdura.kernel.context.code_run_definitions import (
    CodeRunSubmitted,
    InferenceEnded,
    InferenceRequestRecorded,
    settled_answers,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunSettlement,
    InferenceAdmission,
    InferenceContextFull,
    InferencePhase,
    code_run_public_execution_id,
    inference_public_id,
)
from perdura.kernel.context.conversation_projection import awaited_message_id
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.inference_admission import (
    InferenceAdmitted,
    InferenceTerminated,
)
from perdura.kernel.context.inference_reading import historical_runs
from perdura.kernel.context.messages import ConversationInputAssigned, RunAdmitted
from perdura.kernel.context.routing import InputRouted
from perdura.kernel.context.state import (
    ContextHistoryNotLoaded,
    ContextState,
)
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.inbox.inputs import conversation_input, inbox_id
from perdura.kernel.inbox.models import RunDelivery
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.legacy.steps import StepProjectionFacts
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
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.messages import (
    RunChanged,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.kernel.syscall.messages import (
    SyscallRequested,
    SyscallSettledInError,
    SyscallSucceeded,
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
    RunId,
    StepId,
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


def _failed_run(message: Message) -> RunId | None:
    """The Inference this Message failed, whose taken-in Messages read as failed."""

    payload = message.data
    if isinstance(payload, StepExitRecorded) and payload.phase is RunPhase.FAILED:
        return payload.run_id
    if isinstance(payload, RunChanged) and payload.run.phase is RunPhase.FAILED:
        return payload.run.invocation.run_id
    return None


def _source_messages(
    state: ContextState, inputs: tuple[MessageId, ...]
) -> set[MessageId]:
    """The messages of a channel that these inputs brought."""

    # An input names the Message it carries after it settles too.
    return {
        source
        for identity in inputs
        if (source := state.inbox.source_of(identity)) is not None
    }


def _reconsumed_inputs(state: ContextState, message: Message) -> set[MessageId]:
    """The inputs whose consumer this Message changed.

    Awaiting code, a subscription or a route takes an input; a wait that ended
    without its answer gives it back.
    """

    payload = message.data
    if isinstance(payload, EventFired):
        return set() if payload.claimed_input is None else {payload.claimed_input}
    if isinstance(payload, InputRouted):
        return {payload.input_message_id}
    if isinstance(payload, (SyscallRequested, SyscallSucceeded)):
        # A claim is live while its operation runs; only an operation that
        # awaited an answer can have settled the one it claimed.
        awaited = isinstance(payload, SyscallSucceeded) and (
            awaited_message_id(state.operations.require(payload.operation_id))
            is not None
        )
        return {
            item.source_message_id
            for item in (state.inbox.all_entries() if awaited else state.inbox.entries)
            if item.claimed_by is not None
            and item.claimed_by.consumer_id == payload.operation_id
        }
    if isinstance(payload, SyscallSettledInError):
        anchor = awaited_message_id(state.operations.require(payload.operation_id))
        return {
            item.source_message_id
            for item in state.inbox.all_entries()
            if anchor is not None
            and item.channel_id is not None
            and state.communication.posted_message(item.source_message_id).reply_to
            == anchor
        }
    if isinstance(payload, CodeRunSettlement):
        return _source_messages(state, payload.unread_answers)
    if (
        isinstance(payload, (InferenceEnded, InferenceContextFull))
        and payload.inference_origin is not None
    ):
        return _source_messages(
            state, settled_answers(state, payload.inference_origin.input_message_id)
        )
    return set()


def _channel_delivery_updates(
    state: ContextState,
    channel_id: ChannelId,
    at: LogPosition,
    message: Message,
    ended_step: StepProjectionFacts | None,
) -> list[PostedCommunicationMessage]:
    affected: set[MessageId] = set()
    failed_run = _failed_run(message)
    if failed_run is not None:
        affected.update(
            entry.message_id
            for entry in state.inbox.all_entries()
            if any(delivery.run_id == failed_run for delivery in entry.run_deliveries)
        )
    payload = message.data
    if isinstance(payload, InferenceAdmitted):
        admission = payload.admission
        affected.add(admission.origin.input_message_id)
        affected.update(
            _source_messages(
                state,
                (admission.origin.input_message_id, *admission.additional_input_ids),
            )
        )
        if admission.communication_origin is not None:
            affected.add(admission.communication_origin.message_id)
    if isinstance(payload, InferenceTerminated):
        admission = state.code_runs.inference_admission(payload.inference_id)
        if admission is not None:
            affected.add(admission.origin.input_message_id)
            affected.update(
                _source_messages(
                    state,
                    (
                        admission.origin.input_message_id,
                        *admission.additional_input_ids,
                    ),
                )
            )
            if admission.communication_origin is not None:
                affected.add(admission.communication_origin.message_id)
    if isinstance(payload, StepStarted):
        affected.update(payload.step.inbox_message_ids)
    if ended_step is not None:
        affected.update(ended_step.inbox_message_ids)
    if isinstance(payload, ConversationInputAssigned):
        affected.add(payload.origin.message_id)
    if isinstance(payload, RunAdmitted):
        origin = payload.run.invocation.communication_origin
        if origin is not None:
            affected.add(origin.message_id)
    if isinstance(payload, (CodeRunSubmitted, InferenceEnded, InferenceContextFull)):
        # Each can end an Inference, which takes its input in.
        if payload.inference_origin is not None:
            affected.add(payload.inference_origin.input_message_id)
    affected.update(_reconsumed_inputs(state, message))
    index = communication_index(state.communication)
    positions = sorted(
        position
        for identity in affected
        if (position := index.position(identity)) is not None
        and index.messages[position].channel_id == channel_id
    )
    return [index.messages[position] for position in positions]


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


class ContextCommunicationRuntime(Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    async def current(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def snapshot(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def read_replay_step(
        self, call_context: BoundaryCallContext, context_id: ContextId, step_id: StepId
    ) -> StepProjectionFacts: ...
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
        self, call: BoundaryCallContext, state: ContextState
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


def channel_reader(state: ContextState, channel_id: ChannelId) -> EndpointId:
    state.communication.channel(channel_id)
    matches = tuple(
        endpoint
        for endpoint in reader_endpoints(state)
        if state.communication.is_member(channel_id, endpoint)
    )
    if len(matches) != 1:
        raise ContextAccessDenied(
            "Channel requires exactly one registered operator membership"
        )
    return matches[0]


def endpoint_identity(
    state: ContextState, endpoint_id: EndpointId
) -> ChannelSenderIdentity:
    descriptor = state.communication.endpoint(endpoint_id).endpoint.descriptor
    context_id = None
    transport_label = None
    if isinstance(descriptor, ContextEndpointDescriptor):
        display_name = descriptor.display_name
        context_id = descriptor.context_id
    elif isinstance(descriptor, ImEndpointDescriptor):
        display_name = descriptor.name
        context_id = descriptor.owner_context_id
        transport_label = plugin_display_name(descriptor.platform)
    elif isinstance(descriptor, ImportedEndpointDescriptor):
        display_name = descriptor.name
        transport_label = descriptor.source
    elif isinstance(descriptor, EmailEndpointDescriptor):
        display_name = descriptor.mailbox_address
    else:
        raise ValueError("Unsupported native communication endpoint")
    return ChannelSenderIdentity(
        endpoint_id=str(endpoint_id),
        endpoint_kind=descriptor.kind.value,
        display_name=display_name,
        transport_label=transport_label,
        avatar_label="".join(word[0] for word in display_name.split()[:2]).upper(),
        is_user=resolve_endpoint_authority(descriptor) is MessageAuthority.USER,
        is_operator=isinstance(descriptor, ImEndpointDescriptor)
        and descriptor.platform == "dashboard",
        context_id=context_id,
    )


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
        admission = state.code_runs.inference_for_public_id(delivery.run_id)
        if admission is not None and admission.lifecycle is not None:
            origin = admission.communication_origin
            input_id = (
                admission.origin.input_message_id
                if origin is None
                else origin.message_id
            )
            if (
                admission.lifecycle.phase is InferencePhase.SUCCEEDED
                and input_id == message_id
            ):
                return inference_public_id(admission.origin)
            continue
        run = run_by_id(state, delivery.run_id)
        invocation = run.invocation
        incoming = invocation.communication_origin
        input_id = (
            invocation.wake_message_id if incoming is None else incoming.message_id
        )
        if run.phase is RunPhase.SUCCEEDED and input_id == message_id:
            return InferenceAddress(str(invocation.run_id))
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
        run = next(
            (
                item
                for item in legacy_runs.retained_runs(state)
                if item.invocation.context_id == content.context_id
                and item.invocation.run_id == content.run_id
            ),
            None,
        )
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
                delivery=state.delivery,
                request_message_id=message.message_id,
                owning_run_phase=RunPhase(admission.lifecycle.phase.value)
                if admission is not None and admission.lifecycle is not None
                else None
                if run is None
                else run.phase,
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
        admission = state.code_runs.inference_for_public_id(delivery.run_id)
        inference_failed = (
            admission.lifecycle.phase is InferencePhase.FAILED
            if admission is not None and admission.lifecycle is not None
            else run_finally_failed(run_by_id(state, delivery.run_id))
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


def addressable_channel_message_meta(
    view: ChannelMessageMeta,
) -> AddressableChannelMessageMeta:
    return AddressableChannelMessageMeta(
        name=view.name,
        sender_endpoint_id=view.sender_endpoint_id,
        sender_name=view.sender_name,
        sender_is_user=view.sender_is_user,
        sender_identity=view.sender_identity,
        origin=None
        if view.origin is None
        else AddressableCommunicationOrigin(context_id=view.origin.context_id),
        reply_parent=view.reply_parent,
        reply_summary=view.reply_summary,
    )


def addressable_channel_message_data(
    view: ChannelMessageData,
) -> AddressableChannelMessageData:
    if isinstance(view, ChannelInteractionRequestData):
        return AddressableChannelInteractionRequestData(
            context_id=view.context_id,
            request=view.request,
            lifecycle=view.lifecycle,
        )
    if isinstance(view, ChannelInteractionDecisionData):
        return ChannelInteractionResponseData(response=view.response)
    return view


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


async def _stored_message_page(
    reads: StoredMessageReads,
    state: ContextState,
    channel_id: ChannelId,
    *,
    limit: int,
    cursor: MessageId | None,
    sender: EndpointId | None,
    kind: MessageContentKind | None,
) -> ChannelMessagePage:
    """`messages_for_channel` paged from the store, newest first."""

    page = await stored_channel_slice(
        reads,
        state,
        channel_id,
        limit=limit,
        cursor=cursor,
        sender=sender,
        kind=kind,
    )
    return ChannelMessagePage(
        messages=[
            channel_message_view(
                message, state=page.viewed, reply_counts=page.reply_counts
            )
            for message in page.messages
        ],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
        stream_cursor=encode_message_log_cursor(
            state.log_position,
            context_id=state.record.context_id,
            channel_id=channel_id,
        ),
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


async def _stored_reply_thread_page(
    reads: StoredMessageReads,
    state: ContextState,
    channel_id: ChannelId,
    anchor: MessageId,
    *,
    limit: int,
    cursor: MessageId | None,
) -> ChannelReplyThreadPage:
    """`reply_thread_for_channel` from the Channel's stored reply edges."""

    page = await stored_thread_slice(
        reads, state, channel_id, anchor, limit=limit, cursor=cursor
    )
    return ChannelReplyThreadPage(
        root=channel_message_view(
            page.root, state=page.viewed, reply_counts=page.reply_counts
        ),
        replies=[
            channel_message_view(
                message, state=page.viewed, reply_counts=page.reply_counts
            )
            for message in page.replies
        ],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


class ChannelApplicationService(Protocol):
    def invalidate_backend(self) -> None: ...

    async def list_channels(
        self, context_id: ContextId, *, call_context: BoundaryCallContext
    ) -> Result[list[Channel], BoundaryError]: ...
    async def list_messages(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        limit: int,
        cursor: MessageId | None,
        sender: EndpointId | None = None,
        kind: str | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[ChannelMessagePage, BoundaryError]: ...
    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MessageRequest,
        *,
        call_context: MutationCallContext,
    ) -> Result[MessageReceipt, BoundaryError]: ...
    async def get_reply_thread(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        anchor: MessageId,
        limit: int,
        cursor: MessageId | None,
        call_context: BoundaryCallContext,
    ) -> Result[ChannelReplyThreadPage, BoundaryError]: ...
    async def rename_channel(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        name: str,
        *,
        call_context: MutationCallContext,
    ) -> Result[Channel, BoundaryError]: ...
    async def mark_channel_seen(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MarkChannelSeenRequest,
        *,
        call_context: MutationCallContext,
    ) -> Result[ChannelSeen, BoundaryError]: ...
    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None,
        call_context: BoundaryCallContext,
    ) -> Result[AsyncGenerator[ChannelEvent], BoundaryError]: ...

    async def open_projection_stream(
        self,
        *,
        context_id: ContextId | None,
        after_cursor: MessageLogCursor | None,
        call_context: BoundaryCallContext,
    ) -> Result[AsyncGenerator[DashboardProjectionEvent], BoundaryError]: ...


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

    async def _view_state(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> tuple[ContextState, StoredMessageReads | None]:
        """The current state, and paged reads of what a current view lacks.

        A complete state needs no reads; a port that pages no store loads one.
        """

        state = await self._runtime.current(call, context_id)
        if state.communication.is_complete and state.inbox.history_loaded:
            return state, None
        source = stored_messages_source(self._runtime)
        if source is None:
            return await self._runtime.snapshot(call, context_id), None
        return state, await source.stored_messages(call, state)

    async def _channels(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        reads: StoredMessageReads | None = None,
    ) -> list[Channel]:
        pending = await self._runtime.pending_requests(call, state)
        shown = reader_channel_ids(state)
        tallies: dict[ChannelId, tuple[int, PostedCommunicationMessage | None]] = {}
        if reads is None:
            attention = channel_attention(state, pending)
            for channel_id in shown:
                summary = channel_summary(state.communication, channel_id)
                if summary is None:
                    raise ValueError("Channel disappeared from immutable state")
                tallies[channel_id] = (
                    summary.message_count,
                    None
                    if summary.last_message_id is None
                    else state.communication.posted_message(summary.last_message_id),
                )
        else:
            attention = await stored_channel_attention(
                reads,
                await stored_attention_facts(reads, state, reader_endpoints(state)),
                pending,
            )
            latest: list[StoredMessage] = []
            for channel_id in shown:
                tally = await reads.channel_tally(channel_id)
                if tally.latest is not None:
                    latest.append(tally.latest)
                tallies[channel_id] = (
                    tally.message_count,
                    None if tally.latest is None else tally.latest.message,
                )
            state = await holding(reads, state, latest)
        result = []
        for projection in state.communication.channels:
            channel_id = projection.definition.channel_id
            if channel_id not in shown:
                continue
            message_count, last = tallies[channel_id]
            identities = [
                endpoint_identity(state, member.endpoint.endpoint_id)
                for member in members_for_channel(state.communication, channel_id)
            ]
            counts = attention.get(channel_id)
            source_context_ids = [
                identity.context_id
                for identity in identities
                if identity.endpoint_kind == "context"
                and identity.context_id is not None
            ]
            result.append(
                Channel(
                    channel_id=channel_id,
                    name=projection.definition.name,
                    members=[
                        ChannelParticipant(
                            endpoint_id=EndpointId(identity.endpoint_id),
                            name=identity.display_name,
                            endpoint_kind=identity.endpoint_kind,
                            transport_label=identity.transport_label,
                            context_id=identity.context_id,
                            is_user=identity.is_user,
                        )
                        for identity in identities
                    ],
                    member_count=len(identities),
                    created_at=float(projection.created_at),
                    message_count=message_count,
                    last_at=None if last is None else float(last.occurred_at),
                    is_default=state.record.context_id in source_context_ids,
                    source_context_ids=source_context_ids,
                    unread_count=0
                    if counts is None
                    else counts.unread_info_message_count,
                    first_unread_message_id=None
                    if counts is None
                    else counts.first_unread_info_message_id,
                    pending_request_count=0
                    if counts is None
                    else counts.pending_request_count,
                    last_message=None
                    if last is None
                    else ChannelLastMessageView(
                        message_id=last.message_id,
                        sender_display_name=endpoint_identity(
                            state, last.sender_endpoint_id
                        ).display_name,
                        preview=message_preview_text(
                            last, communication=state.communication
                        ),
                    ),
                    has_active_run=state.code_runs.active_inference() is not None
                    or any(
                        run.phase not in SETTLED_RUN_PHASES
                        for run in historical_runs(state)
                    ),
                )
            )
        return result

    async def list_channels(
        self, context_id: ContextId, *, call_context: BoundaryCallContext
    ) -> Result[list[Channel], BoundaryError]:
        async def execute() -> list[Channel]:
            return await self._channels(
                call_context, *await self._view_state(call_context, context_id)
            )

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
        async def execute() -> ChannelMessagePage:
            state, reads = await self._view_state(call_context, context_id)
            channel_reader(state, channel_id)
            if reads is not None:
                return await _stored_message_page(
                    reads,
                    state,
                    channel_id,
                    limit=limit,
                    cursor=cursor,
                    sender=sender,
                    kind=None if kind is None else MessageContentKind(kind),
                )
            page = messages_for_channel(
                state.communication,
                channel_id,
                limit=limit,
                before_message_id=cursor,
                sender_endpoint_id=sender,
                content_kind=None if kind is None else MessageContentKind(kind),
            )
            return ChannelMessagePage(
                messages=[
                    channel_message_view(message, state=state)
                    for message in page.messages
                ],
                has_more=page.has_more,
                next_cursor=page.next_before_message_id,
                stream_cursor=encode_message_log_cursor(
                    state.log_position, context_id=context_id, channel_id=channel_id
                ),
            )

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
        async def execute() -> ChannelReplyThreadPage:
            state, reads = await self._view_state(call_context, context_id)
            channel_reader(state, channel_id)
            if reads is not None:
                return await _stored_reply_thread_page(
                    reads, state, channel_id, anchor, limit=limit, cursor=cursor
                )
            page = reply_thread_for_channel(
                state.communication, channel_id, anchor, limit=limit, cursor=cursor
            )
            return ChannelReplyThreadPage(
                root=channel_message_view(page.root, state=state),
                replies=[
                    channel_message_view(message, state=state)
                    for message in page.replies
                ],
                has_more=page.has_more,
                next_cursor=page.next_cursor,
            )

        return await boundary_result(execute)

    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MessageRequest,
        *,
        call_context: MutationCallContext,
    ) -> Result[MessageReceipt, BoundaryError]:
        async def post(_restored: ContextState | None) -> MessageReceipt:
            state = await self._runtime.snapshot(call_context.call, context_id)
            await self._runtime.require_context_access_held(context_id)
            sender = channel_reader(state, channel_id)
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
                lambda _admitted, restored: post(restored),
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
                state = await self._runtime.snapshot(call_context.call, context_id)
                channel_reader(state, channel_id)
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
                updated = await self._runtime.snapshot(call_context.call, context_id)
                return next(
                    channel
                    for channel in await self._channels(call_context.call, updated)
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
                state = await self._runtime.snapshot(call_context.call, context_id)
                reader = channel_reader(state, channel_id)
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
                updated = await self._runtime.snapshot(call_context.call, context_id)
                cursor = communication_index(updated.communication).read_cursor(
                    channel_id, reader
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
            state = await self._runtime.current(call_context, context_id)
            channel_reader(state, channel_id)
            position, event_index = (
                (state.log_position, None)
                if after_cursor is None
                else decode_message_log_checkpoint(
                    after_cursor, context_id=context_id, channel_id=channel_id
                )
            )
            if position > state.log_position:
                raise ValueError("Channel cursor is ahead of its source log")
            return self._stream(
                call_context, context_id, channel_id, position, event_index
            )

        return await boundary_result(execute)

    async def _ended_step(
        self, call: BoundaryCallContext, state: ContextState, message: Message
    ) -> StepProjectionFacts | None:
        """The Step this Message ended, read alone when its history is not loaded."""

        payload = message.data
        if not isinstance(payload, StepExitRecorded):
            return None
        try:
            return legacy_steps.find_step(state, payload.step_id)
        except ContextHistoryNotLoaded:
            return await self._runtime.read_replay_step(
                call, state.record.context_id, payload.step_id
            )

    async def _changed(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        channel_id: ChannelId,
        at: LogPosition,
        message: Message,
    ) -> list[PostedCommunicationMessage]:
        """The Channel's Messages one logged fact posted or changed."""

        if message.meta.name == MESSAGE_POSTED:
            posted = state.communication.posted_message(message.meta.id)
            if posted.channel_id != channel_id:
                return []
            changed = [posted]
            if posted.reply_to is not None:
                thread = reply_thread_for_channel(
                    state.communication,
                    channel_id,
                    posted.message_id,
                    limit=1,
                )
                changed.append(thread.root)
            return changed
        return _channel_delivery_updates(
            state,
            channel_id,
            at,
            message,
            await self._ended_step(call, state, message),
        )

    async def _changed_views(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        channel_id: ChannelId,
        at: LogPosition,
        message: Message,
    ) -> list[ChannelMessageView]:
        """The views of the Channel's Messages one logged fact posted or changed.

        A current view reads each Message the fact names, and the Channel's
        reply counts, from the store.
        """

        async def views(
            viewed: ContextState,
            counts: Mapping[MessageId, int] | None,
            reads: StoredMessageReads | None = None,
        ) -> list[ChannelMessageView]:
            changed = await self._changed(call, viewed, channel_id, at, message)
            if reads is not None:
                viewed = await holding_settled_inputs(
                    reads, viewed, frozenset(item.message_id for item in changed)
                )
            return [
                channel_message_view(posted, state=viewed, reply_counts=counts)
                for posted in changed
            ]

        if state.communication.is_complete and state.inbox.history_loaded:
            return await views(state, None)
        try:
            return await self._stored_views(call, state, channel_id, views)
        except ContextHistoryNotLoaded:
            # Inputs that ended are history: their views read the snapshot.
            return await views(
                await self._runtime.snapshot(call, state.record.context_id), None
            )

    async def _stored_views(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        channel_id: ChannelId,
        views: Callable[
            [ContextState, Mapping[MessageId, int] | None, StoredMessageReads | None],
            Awaitable[list[ChannelMessageView]],
        ],
    ) -> list[ChannelMessageView]:
        source = stored_messages_source(self._runtime)
        if source is None:
            state = await self._runtime.snapshot(call, state.record.context_id)
            return await views(state, None, None)
        reads = await source.stored_messages(call, state)
        counts = stored_reply_counts(await reads.reply_edges(channel_id))
        return await resolving(
            reads, state, lambda viewed: views(viewed, counts, reads)
        )

    async def _stream(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        channel_id: ChannelId,
        position: LogPosition,
        event_index: int | None,
    ) -> AsyncGenerator[ChannelEvent]:
        subscription = self._runtime.subscribe(context_id)
        try:
            cursor = (
                position if event_index is None else LogPosition(max(0, position - 1))
            )
            while True:
                state = await self._runtime.current(call, context_id)
                channel_reader(state, channel_id)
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
                    state = await self._runtime.current(call, context_id)
                    channel_reader(state, channel_id)
                    views = await self._changed_views(
                        call, state, channel_id, at, message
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
            state = await self._runtime.snapshot(call_context, context_id)
            position = (
                state.log_position
                if after_cursor is None
                else decode_message_log_cursor(after_cursor, context_id=context_id)
            )
            if position > state.log_position:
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
                await self._runtime.snapshot(call, context_id)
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
