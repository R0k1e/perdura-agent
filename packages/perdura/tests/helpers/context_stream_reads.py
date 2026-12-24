"""Native invalidations resume exact source logs and coalesce global hints."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from perdura.app.application_boundary import BoundaryCallContext, MutationCallContext
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.actor.log_advance import LogAdvanceHub, LogAdvanceSubscription
from perdura.kernel.communication.models import PostedCommunicationMessage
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
)

from helpers.held_contexts import HeldContext
from helpers.long_context_history import LONG_CONTEXT_ID, long_context


class TrackedSubscription:
    def __init__(self, inner: LogAdvanceSubscription):
        self.inner = inner
        self.closed = False

    async def receive(self) -> LogPosition:
        return await self.inner.receive()

    async def aclose(self) -> None:
        self.closed = True
        await self.inner.aclose()


class ContextStreamReads:
    def __init__(self):
        self.fixture = long_context(
            runs=1,
            steps_per_run=4,
            messages_per_run=3,
        )
        state = self.fixture.state
        self.context = HeldContext(state.record)
        self.context.write(
            lambda tx: tx.put(
                *state.communication.endpoints,
                *state.communication.channels,
                *state.communication.memberships,
                *state.communication.all_messages(),
            )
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
        return self.context.ask(question, position=self.fixture.state.log_position)

    async def current(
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
