"""Invalidations resume exact source logs and coalesce global hints."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryCallContext, MutationCallContext
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.actor.log_advance import LogAdvanceHub, LogAdvanceSubscription
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

from helpers.communication_state import context_endpoint, dashboard_endpoint
from helpers.context_stream_reads import TrackedSubscription
from helpers.conversation_rows import channel_rows
from helpers.held_contexts import HeldContext
from helpers.long_context_history import LONG_CONTEXT_ID

_POSITION = LogPosition(20)


class ContextStreamReads:
    """One Context with a conversation, and the changes a stream reads from it."""

    def __init__(self) -> None:
        channel = operator_channel_id(LONG_CONTEXT_ID)
        agent = context_endpoint_id(LONG_CONTEXT_ID)
        person = dashboard_endpoint_id(LONG_CONTEXT_ID)
        posted = tuple(
            PostedCommunicationMessage(
                message_id=MessageId(f"recorded-{index}"),
                channel_id=channel,
                sender_endpoint_id=person,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=f"Recorded {index}"
                ),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(float(index)),
                origin=None,
            )
            for index in range(1, 4)
        )
        self.context = HeldContext(
            ContextRecord(
                context_id=LONG_CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Research",
                opened_message_id=MessageId("opened"),
            )
        )
        self.context.write(
            lambda tx: tx.put(
                context_endpoint(str(LONG_CONTEXT_ID)),
                dashboard_endpoint(str(LONG_CONTEXT_ID)),
                *channel_rows(channel, agent, person),
                *posted,
            )
        )
        self.fixture = SimpleNamespace(
            state=SimpleNamespace(log_position=_POSITION),
            log={item.message_id: _log_message(item) for item in posted},
        )
        self.local = LogAdvanceHub(location="test.context.projection")
        self.activity = LogAdvanceHub(location="test.instance.activity")
        self.history_reads: list[LogPosition] = []
        self.directory_reads = 0
        self.subscriptions: list[TrackedSubscription] = []
        self.denied = False
        self.messages: MessageLogPage = ()

    def hold(self) -> AbstractAsyncContextManager[None]:
        raise AssertionError("Projection reads do not mutate")

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        if self.denied:
            raise ContextAccessDenied("Context access revoked")
        if context_id != LONG_CONTEXT_ID:
            raise LookupError("Unknown Context")
        return self.context.ask(question, position=_POSITION)

    async def now(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        return await self.read(call_context, context_id, context_now)

    async def require_context_access_held(self, context_id: ContextId) -> None:
        raise AssertionError("Projection reads do not mutate")

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        raise AssertionError("Projection reads do not mutate")

    def command_time(self) -> OccurredAt:
        raise AssertionError("Projection reads do not author facts")

    def subscribe(self, context_id: ContextId) -> TrackedSubscription:
        subscription = TrackedSubscription(self.local.subscribe())
        self.subscriptions.append(subscription)
        return subscription

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        self.history_reads.append(position)
        return tuple(row for row in self.messages if row[0] > position)[:limit]

    async def read_run_stream_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        return await self.read_after(context_id, position, limit=limit)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        raise AssertionError("Projection streams read pages")

    async def pending_requests(
        self, call_context: BoundaryCallContext, state: ContextNow
    ) -> tuple[PostedCommunicationMessage, ...]:
        raise AssertionError("Invalidation does not classify interactions")

    def subscribe_activity(self) -> LogAdvanceSubscription:
        return self.activity.subscribe()

    def subscribe_changes(self):
        return self.activity.subscribe_changes()

    def invalidate_backend(self) -> None:
        self.activity.publish_backend().unwrap()

    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory:
        if self.denied:
            raise ContextAccessDenied("Operator access revoked")
        self.directory_reads += 1
        return ContextDirectory()

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        raise AssertionError("Invalidation does not read resource bodies")

    async def close(self) -> None:
        await self.local.aclose()
        await self.activity.aclose()


def _log_message(posted: PostedCommunicationMessage) -> Message:
    return Message(
        meta=MessageMeta(
            id=posted.message_id,
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("communication"),
            ),
            at=posted.occurred_at,
        ),
        data=MessagePosted(
            channel_id=posted.channel_id,
            sender_endpoint_id=posted.sender_endpoint_id,
            content=posted.content,
            attachments=posted.attachments,
            origin=posted.origin,
        ),
    )
