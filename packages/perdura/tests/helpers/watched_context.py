"""A Context whose watched files are real, as its event binding reaches it."""

import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from anyio import fail_after, sleep, to_thread, wait_all_tasks_blocked
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscription,
    FileChangeKind,
    FileEventValue,
    RecordExternalEventFire,
    RegisterEventSubscription,
    SubscriptionId,
)
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.rows import SUBSCRIPTION
from perdura.kernel.instance.webhooks import InstanceWebhookState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, MessageLogPage
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
)

from helpers.context_store import open_context_store
from helpers.lived_context import LivedContext
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


class WatchedContext(LivedContext):
    """What happened in it is committed; only the Host around it is not here."""

    root: Path
    workspace: Path
    # Runs before the log is read for registrations, as another writer may.
    before_reading_registrations: Callable[[], Awaitable[object]] | None = None
    # Questions and Commands its store still works on.
    _answering = 0

    async def watches(
        self, subscription: EventSubscription, *, registered_at: float | None = None
    ) -> EventSubscriptionRecord:
        """Register a watch; by default after every file written so far."""

        identity = str(subscription.subscription_id)
        # A file's time comes from a clock that may trail this one.
        at = time.time() + 1.0 if registered_at is None else registered_at
        await self.happens(
            REGISTER_EVENT_SUBSCRIPTION,
            RegisterEventSubscription(
                subscription=subscription,
                event_message_id=MessageId(f"{identity}:registered"),
                schedule_message_id=None,
                occurred_at=OccurredAt(at),
            ),
        )
        return await self.subscription(subscription.subscription_id)

    async def subscription(self, identity: SubscriptionId) -> EventSubscriptionRecord:
        held = await self.store.read(lambda rows: rows.get(SUBSCRIPTION, str(identity)))
        assert held is not None
        return held

    async def stops_watching(self, identity: SubscriptionId) -> None:
        await self.happens(
            CANCEL_EVENT_SUBSCRIPTION,
            CancelEventSubscription(
                subscription_id=identity,
                event_message_id=MessageId(f"{identity}:cancelled"),
                schedule_message_id=None,
                occurred_at=OccurredAt(self.time),
            ),
        )

    async def fired(
        self, identity: SubscriptionId, path: str, change: FileChangeKind
    ) -> None:
        """An earlier Host fired this watch once."""

        # Its time is compared with the times of files.
        at = self.command_time()
        await self.happens(
            RECORD_EXTERNAL_EVENT_FIRE,
            RecordExternalEventFire(
                subscription_id=identity,
                source=FileEventValue(path=path, change=change, occurred_at=at),
                event_message_id=MessageId(f"{identity}:fired"),
                instance_delivery_message_id=None,
                occurred_at=at,
            ),
        )

    async def code_ran(self) -> None:
        """Some code of the Agent started and ended."""

        await self.ends(await self.runs(f"code-run-{self.time}"))

    async def settled(self) -> None:
        """Return once everything that began has ended or waits for an event.

        A change belongs to whoever reads it first: the installation of a
        watcher or a kernel notification can have taken it and still be on the
        way to submit it. Blocked tasks alone do not show that, because a task
        whose store or worker thread works for it is blocked too.
        """

        threads = to_thread.current_default_thread_limiter()
        with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await wait_all_tasks_blocked()
            while self._answering or threads.borrowed_tokens:
                await sleep(0.001)
                await wait_all_tasks_blocked()

    @contextmanager
    def _answers(self) -> Iterator[None]:
        self._answering += 1
        try:
            yield
        finally:
            self._answering -= 1

    async def read[AnswerT](self, *asked: object) -> AnswerT:
        with self._answers():
            return await super().read(*asked)

    async def submit(self, *sent: object, **deadline: object) -> AppendReceipt:
        with self._answers():
            return await super().submit(*sent, **deadline)

    async def read_by_name(
        self, *asked: object, after: LogPosition, limit: int
    ) -> MessageLogPage:
        if (interrupt := self.before_reading_registrations) is not None:
            self.before_reading_registrations = None
            await interrupt()
        with self._answers():
            return await super().read_by_name(*asked, after=after, limit=limit)

    def command_time(self) -> OccurredAt:
        return OccurredAt(time.time())

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots:
        assert context_id == self.store.context_id
        return ContextFilesystemRoots(
            workspace_namespace=FilesystemNamespace.HOST,
            workspace=self.workspace
            if run_id is None
            else self.root / str(run_id) / "workdir",
            shared=self.root / "shared",
        )

    @property
    def webhook_state(self) -> InstanceWebhookState:
        return InstanceWebhookState()

    async def submit_instance(self, command: Command) -> object:
        raise AssertionError(f"No webhook asks the Instance for {command.name}")


async def open_watched_context(
    root: Path, context_id: ContextId, *, workspace: Path | None = None
) -> WatchedContext:
    """An open Context below `root`, which watches nothing yet."""

    # Where a Host keeps it: the folder of a Context exists before any watcher
    # does, and what a watcher may read is derived from the folders that exist.
    store = context_store_path(root, context_id)
    store.parent.mkdir(parents=True, exist_ok=True)
    context = WatchedContext(await open_context_store(store, context_id=context_id))
    context.root = root
    context.workspace = workspace or root / "workspace"
    return context


__all__ = ["WatchedContext", "open_watched_context"]
