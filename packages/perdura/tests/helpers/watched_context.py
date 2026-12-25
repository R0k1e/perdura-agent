"""A Context whose watched files are real, as its event binding reaches it."""

import time
from collections.abc import Awaitable, Callable
from pathlib import Path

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
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.rows import SUBSCRIPTION
from perdura.kernel.instance.webhooks import InstanceWebhookState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import MessageLogPage
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
)

from helpers.context_store import open_context_store
from helpers.lived_context import LivedContext


class WatchedContext(LivedContext):
    """What happened in it is committed; only the Host around it is not here."""

    root: Path
    workspace: Path
    # Runs before the log is read for registrations, as another writer may.
    before_reading_registrations: Callable[[], Awaitable[object]] | None = None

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

    async def read_by_name(
        self, *asked: object, after: LogPosition, limit: int
    ) -> MessageLogPage:
        if (interrupt := self.before_reading_registrations) is not None:
            self.before_reading_registrations = None
            await interrupt()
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

    store = root / "store"
    store.mkdir(parents=True, exist_ok=True)
    context = WatchedContext(
        await open_context_store(store / "domain.db", context_id=context_id)
    )
    context.root = root
    context.workspace = workspace or root / "workspace"
    return context


__all__ = ["WatchedContext", "open_watched_context"]
