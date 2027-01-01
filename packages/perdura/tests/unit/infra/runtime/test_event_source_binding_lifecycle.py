"""Context stop joins real owned notification resources before returning."""

from pathlib import Path

import anyio
import pytest
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.watched_context import WatchedContext, open_watched_context
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FileEventSource,
    SubscriptionId,
)
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.runtime.native_notification import NativeNotifications
from perdura.primitive.identities import (
    ContextId,
)

_CONTEXT = ContextId("context-watch-lifecycle")


async def _bindings(root: Path) -> tuple[EventSourceBindingRuntime, WatchedContext]:
    watched = root / "watched"
    watched.mkdir(parents=True, exist_ok=True)
    runtime = await open_watched_context(root, _CONTEXT, workspace=watched)
    await runtime.watches(
        EventSubscription(
            subscription_id=SubscriptionId("watch-lifecycle"),
            owner_context_id=_CONTEXT,
            origin=EventSubscriptionOrigin.AGENT,
            source=FileEventSource(paths=("*.txt",)),
            filesystem_source=prepared_host_watch_source(watched),
        )
    )
    bindings = EventSourceBindingRuntime(
        runtime=runtime,
        file_sources=file_watch_authority(runtime, root),
    )
    return bindings, runtime


@pytest.mark.anyio
async def test_stop_immediately_after_start_joins_the_binding_task(
    tmp_path: Path,
) -> None:
    runtime, context = await _bindings(tmp_path)
    async with anyio.create_task_group() as task_group:
        await runtime.start(_CONTEXT, task_group)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await runtime.stop(_CONTEXT)
    await runtime.stop(_CONTEXT)
    await context.close()


@pytest.mark.anyio
async def test_context_stop_waits_until_native_resources_have_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    armed, closing, release, closed = (anyio.Event() for _ in range(4))

    class HeldNotifications(NativeNotifications):
        async def start(self) -> None:
            await super().start()
            armed.set()

        async def aclose(self) -> None:
            with anyio.CancelScope(shield=True):
                closing.set()
                await release.wait()
                await super().aclose()
                closed.set()

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        HeldNotifications,
    )
    runtime, context = await _bindings(tmp_path)
    async with anyio.create_task_group() as task_group:
        await runtime.start(_CONTEXT, task_group)
        await runtime.reconcile(_CONTEXT)
        await armed.wait()
        finished = anyio.Event()

        async def stop() -> None:
            await runtime.stop(_CONTEXT)
            finished.set()

        task_group.start_soon(stop)
        await closing.wait()
        assert not finished.is_set()
        assert not closed.is_set()
        release.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await finished.wait()
        assert closed.is_set()
        await runtime.stop(_CONTEXT)
    await context.close()


@pytest.mark.anyio
async def test_cancelling_an_armed_watcher_joins_without_a_notify_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    armed, closed = anyio.Event(), anyio.Event()

    class ObservedNotifications(NativeNotifications):
        async def start(self) -> None:
            await super().start()
            armed.set()

        async def aclose(self) -> None:
            await super().aclose()
            closed.set()

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        ObservedNotifications,
    )
    runtime, context = await _bindings(tmp_path)
    async with anyio.create_task_group() as task_group:
        await runtime.start(_CONTEXT, task_group)
        await runtime.reconcile(_CONTEXT)
        await armed.wait()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await runtime.stop(_CONTEXT)
        assert closed.is_set()
    await runtime.stop(_CONTEXT)
    await context.close()
