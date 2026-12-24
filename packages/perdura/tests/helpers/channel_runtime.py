"""What the Channels of one lived Context are served through, as a Host does."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import Message
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.app.application_boundary import BoundaryCallContext, MutationCallContext
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextChangeSubscription,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.pending_requests import answerable, open_requests
from perdura.kernel.communication.read_cursor_commands import AdvanceChannelReadCursor
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)

from helpers.context_stream_reads import TrackedSubscription
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext


class ChannelRuntime:
    """One Context, whose stream ends once everything it stated was read."""

    def __init__(self, context: LivedContext) -> None:
        self.context = context
        self.changes = LogAdvanceHub(location="test.channel")
        self.subscriptions: list[TrackedSubscription] = []

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        return await self.context.read(call, context_id, question)

    async def current(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        return await self.context.now(call_context, context_id)

    def hold(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def require_context_access_held(self, context_id: ContextId) -> None:
        now = await self.context.now(context_id)
        if now.record.lifecycle is not ContextLifecycle.OPEN:
            raise ContextAccessDenied("The Context is closed")

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        # As a Host does: only a reader's cursor still moves in a closed Context.
        if not isinstance(command.data, AdvanceChannelReadCursor):
            await self.require_context_access_held(context_id)
        return await self.context.submit(context_id, command)

    def command_time(self) -> OccurredAt:
        return self.context.command_time()

    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextNow
    ) -> tuple[PostedCommunicationMessage, ...]:
        def reached(rows: ContextRows) -> tuple[PostedCommunicationMessage, ...]:
            cards = open_requests(rows)
            wanted = answerable(rows, cards)
            return tuple(card for card in cards if card.message_id in wanted)

        return await self.context.read(state.record.context_id, reached)

    def subscribe(self, context_id: ContextId) -> TrackedSubscription:
        subscription = TrackedSubscription(self.changes.subscribe())
        self.subscriptions.append(subscription)
        return subscription

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        page = await self.context.store.log.read_after(position, limit=limit)
        if not page:
            await self.changes.aclose()
        return page

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.context.get_message(context_id, message_id)

    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        return await self.context.read_command_receipt(context_id, command_id)

    def subscribe_changes(self) -> ContextChangeSubscription:
        return self.changes.subscribe_changes()

    def invalidate_backend(self) -> None:
        raise AssertionError("No Backend changes here")

    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory:
        raise AssertionError("One Channel names its Context")

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        raise AssertionError("A Channel shows no bytes")


async def said(context: LivedContext, text: str, **fields: object) -> MessageId:
    """The Agent writes in its own conversation."""

    context_id = context.store.context_id
    await context.happens(
        POST_MESSAGE,
        post(
            text,
            sender=context_endpoint_id(context_id),
            at=context.time,
            channel_id=operator_channel_id(context_id),
            **fields,
        ),
    )
    return MessageId(text)


async def facts_after(context: LivedContext, position: LogPosition) -> list[Message]:
    return [
        message
        for _at, _version, message in await context.store.log.read_after(
            position, limit=100
        )
    ]


__all__ = ["ChannelRuntime", "facts_after", "said"]
