"""File-event reconciliation cost follows active Context/Run subscriptions."""

from __future__ import annotations

import os
import select
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

import anyio
import pytest
from anyio.lowlevel import checkpoint
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.source_delays import tell_every_outage
from helpers.watched_context import WatchedContext, open_watched_context
from helpers.work_counters import count_path_calls
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    RecordExternalEventFire,
    SubscriptionId,
)
from perdura.infra.runtime.event_source_binding import (
    EventSourceBindingRuntime,
)
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    ContextId,
    RunId,
)
from watchfiles import Change

_KERNEL_NOTIFICATIONS = hasattr(select, "kqueue")
_CONTEXT = ContextId("context-reconcile-work")


async def _after_code_ran(
    bindings: EventSourceBindingRuntime, runtime: WatchedContext
) -> None:
    """The advance a settled CodeRun commits, the moment the Agent's writes are read."""

    await runtime.code_ran()
    await bindings.reconcile(_CONTEXT)
    await runtime.settled()


async def _closed(bindings: EventSourceBindingRuntime, runtime: WatchedContext) -> None:
    await bindings.close()
    await runtime.close()


def _watch_bindings(*, runtime, settle_seconds=0.0, clock=time.monotonic):
    # Most tests here are about which changes are seen. With no settle window a
    # file that reads the same twice in the pass that saw it fires in that pass.
    return EventSourceBindingRuntime(
        runtime=runtime,
        file_sources=file_watch_authority(runtime, runtime.root),
        settle_seconds=settle_seconds,
        clock=clock,
    )


def _run_folder(root: Path, run_id: str) -> Path:
    """A watched folder: everything an Agent may watch here is in its workspace."""

    return root / "workspace" / run_id / "workdir"


def _subscription(
    run_id: RunId,
    *,
    root: Path,
    changes: tuple[FileChangeKind, ...] = (FileChangeKind.MODIFIED,),
    origin: EventSubscriptionOrigin = EventSubscriptionOrigin.AGENT,
) -> EventSubscription:
    directory = _run_folder(root, run_id)
    directory.mkdir(parents=True, exist_ok=True)
    return EventSubscription(
        filesystem_source=prepared_host_watch_source(directory),
        subscription_id=SubscriptionId(f"event:instructions:run_workdir:{run_id}"),
        owner_context_id=_CONTEXT,
        origin=origin,
        source=FileEventSource(
            paths=("AGENTS.md",),
            changes=changes,
            recursive=False,
        ),
    )


async def _context_with_history(
    root: Path, run_count: int, *, retain_active_history: bool = False
) -> WatchedContext:
    """A Context with retained subscriptions; only its latest one is active."""

    runtime = await open_watched_context(root, _CONTEXT)
    for index in range(run_count):
        record = await runtime.watches(_subscription(RunId(f"run-{index}"), root=root))
        if index < run_count - 1 and not retain_active_history:
            await runtime.stops_watching(record.subscription.subscription_id)
    return runtime


class _QuietNotifications(NativeNotifications):
    async def receive(self) -> tuple[NativeNotificationHint, ...]:
        await anyio.sleep_forever()
        raise AssertionError("Quiet notification receiver resumed")


class _Watchers:
    """Retain real native resources, suppressing only delivery hints."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, ...]] = []
        self.roots: tuple[NativeNotificationRoot, ...] = ()
        self.ready = anyio.Event()
        self.send_hints, self.receive_hints = anyio.create_memory_object_stream(100)
        self.processed: anyio.Event | None = None
        # Every directory a census armed, by source token and relative path,
        # in the order it armed them: each one it listed.
        self.armed: list[tuple[str, str]] = []
        self._moved = anyio.Event()

    async def started(self, count: int) -> None:
        """Wait until `count` watchers finished their real installation.

        The native resource starts on a worker thread, which no wait for
        blocked tasks observes.
        """

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while len(self.asked) < count:
                await self._moved.wait()

    async def deliver(self, batch: set[tuple[str, str, Change]]) -> None:
        await self.deliver_hints(
            tuple(
                NativeNotificationHint(
                    source_token=token, relative=relative, change=change
                )
                for token, relative, change in batch
            )
        )

    async def deliver_hints(self, hints: tuple[NativeNotificationHint, ...]) -> None:
        await self.ready.wait()
        processed = anyio.Event()
        await self.send_hints.send((hints, processed))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await processed.wait()

    def batch(self, changes: set[tuple[Change, str]]) -> set[tuple[str, str, Change]]:
        """Translate untrusted hints using roots actually accepted at OS readiness."""
        return {
            (root.token, str(Path(path).relative_to(root.host_path)), change)
            for change, path in changes
            for root in self.roots
            if root.host_path is not None and Path(path).is_relative_to(root.host_path)
        }

    def __call__(
        self, roots: tuple[NativeNotificationRoot, ...]
    ) -> NativeNotifications:
        asked = self.asked
        owner = self

        class Observed(_QuietNotifications):
            async def start(self) -> None:
                await super().start()
                owner.roots = roots
                asked.append(
                    tuple(
                        sorted(
                            str(root.host_path)
                            for root in roots
                            if root.host_path is not None
                        )
                    )
                )
                moved, owner._moved = owner._moved, anyio.Event()
                moved.set()

            def watch_directory(
                self, token: str, relative: str, descriptor: int
            ) -> None:
                super().watch_directory(token, relative, descriptor)
                owner.armed.append((token, relative))

            async def receive(self) -> tuple[NativeNotificationHint, ...]:
                # The binding reaches receive only after both installation
                # censuses have settled. Inject subsequent hints after that
                # real installation window, not alongside its first delta.
                owner.ready.set()
                if owner.processed is not None:
                    owner.processed.set()
                hints, owner.processed = await owner.receive_hints.receive()
                return hints

        return Observed(roots)


if _KERNEL_NOTIFICATIONS:

    class _QuietKernelQueue:
        """A kernel queue that takes every watch and reports none."""

        def __init__(self) -> None:
            self._idle = _new_kernel_queue()

        def fileno(self) -> int:
            return self._idle.fileno()

        def control(self, *_asked: object) -> list[object]:
            return []

        def close(self) -> None:
            self._idle.close()

    _new_kernel_queue = select.kqueue


async def _measure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_count: int,
) -> tuple[int, int, Sequence[Command]]:
    """Filesystem calls of three unchanged advances and one notification."""

    root = (tmp_path / f"context-{run_count}").resolve()
    runtime = await _context_with_history(root, run_count)
    live_run = RunId(f"run-{run_count - 1}")
    changed = _run_folder(root, live_run) / "AGENTS.md"
    changed.write_text("one\n")
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    if _KERNEL_NOTIFICATIONS:
        # The change below is one notification. A kernel that reports it too is
        # a second reader, and the cost of both depends on which comes first.
        monkeypatch.setattr(select, "kqueue", _QuietKernelQueue)
    bindings = _watch_bindings(runtime=runtime)
    counted = count_path_calls(monkeypatch, "resolve", "is_dir", "exists", "stat")
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        await runtime.settled()
        assert len(watchers.asked) == 1
        assert len(watchers.asked[0]) == 1

        assert counted.total() > 0
        counted.reset()
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)
        advance_calls = counted.total()
        await runtime.settled()
        assert len(watchers.asked) == 1

        counted.reset()
        changed.write_text("two, longer\n")
        await watchers.deliver(watchers.batch({(Change.modified, str(changed))}))
        await runtime.settled()
        notification_calls = counted.total()
        monkeypatch.undo()
        await _closed(bindings, runtime)
    return advance_calls, notification_calls, tuple(runtime.submitted)


@pytest.mark.anyio
async def test_an_unchanged_advance_and_one_notification_cost_the_same_at_any_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small_advance, small_notification, small_fired = await _measure(
        tmp_path, monkeypatch, 4
    )
    large_advance, large_notification, large_fired = await _measure(
        tmp_path, monkeypatch, 64
    )

    assert (large_advance, large_notification) == (small_advance, small_notification)
    for fired, run_count in ((small_fired, 4), (large_fired, 64)):
        assert len(fired) == 1
        command = fired[0]
        assert command.name == RECORD_EXTERNAL_EVENT_FIRE
        assert isinstance(command.data, RecordExternalEventFire)
        assert command.data.subscription_id == SubscriptionId(
            f"event:instructions:run_workdir:run-{run_count - 1}"
        )


@pytest.mark.anyio
async def test_a_retained_default_instruction_watch_stays_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    run_id = RunId("run-live")
    runtime, _ = await _agent_context(root)
    retained = await runtime.watches(
        _subscription(run_id, root=root, origin=EventSubscriptionOrigin.RUNTIME)
    )
    instructions = _run_folder(root, run_id) / "AGENTS.md"
    instructions.write_text("Original instructions.\n")
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await runtime.settled()
        instructions.write_text("Revised instructions.\n")
        await _after_code_ran(bindings, runtime)
        assert watchers.asked == []
        assert runtime.submitted == []

        # The same path still works for a separately authorized Agent Event.
        explicit = _subscription(run_id, root=root).model_copy(
            update={
                "subscription_id": SubscriptionId("event:instructions:explicit-agent")
            }
        )
        await runtime.watches(explicit)
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await runtime.settled()
        instructions.write_text("Explicitly observed instruction change.\n")
        await _after_code_ran(bindings, runtime)
        assert _fires(runtime.submitted) == [
            (str(explicit.subscription_id), "AGENTS.md", FileChangeKind.MODIFIED)
        ]
        held = await runtime.subscription(retained.subscription.subscription_id)
        assert held == retained
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_context_agent_watches_outlive_the_code_that_registered_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    runtime = await _context_with_history(root, 4, retain_active_history=True)
    changed = _run_folder(root, "run-0") / "AGENTS.md"
    changed.write_text("one\n")
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await runtime.settled()
        assert watchers.asked == [
            tuple(str(_run_folder(root, f"run-{index}")) for index in range(4))
        ]
        changed.write_text("two, longer\n")
        await watchers.deliver(watchers.batch({(Change.modified, str(changed))}))
        assert _fires(runtime.submitted) == [
            (
                "event:instructions:run_workdir:run-0",
                "AGENTS.md",
                FileChangeKind.MODIFIED,
            ),
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_workspace_created_after_its_subscription_is_watched_at_the_next_advance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing in Context state changes when a Run workspace appears on disk."""

    root = tmp_path.resolve()
    run_id = RunId("run-late")
    runtime = await open_watched_context(root, _CONTEXT)
    await runtime.watches(_subscription(run_id, root=root))
    workspace = _run_folder(root, run_id)
    withdrawn = root / "withdrawn-workdir"
    workspace.rename(withdrawn)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        assert watchers.asked == []

        withdrawn.rename(workspace)
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await runtime.settled()
        assert watchers.asked == [(str(workspace),)]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_new_subscription_replaces_the_watcher_with_every_asked_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    first, second = RunId("run-a"), RunId("run-b")
    runtime = await open_watched_context(root, _CONTEXT)
    await runtime.watches(_subscription(first, root=root))
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await runtime.settled()
        await runtime.watches(_subscription(second, root=root))
        await bindings.reconcile(_CONTEXT)
        await watchers.started(2)
        await runtime.settled()
        assert watchers.asked == [
            (str(_run_folder(root, "run-a")),),
            (str(_run_folder(root, "run-a")), str(_run_folder(root, "run-b"))),
        ]
        await _closed(bindings, runtime)


async def _agent_context(
    root: Path, *, extra: EventSubscription | None = None
) -> tuple[WatchedContext, Path]:
    """One workspace and an optional explicit subscription."""

    workdir = root / "workspace"
    workdir.mkdir(parents=True, exist_ok=True)
    runtime = await open_watched_context(root, _CONTEXT)
    if extra is not None:
        await runtime.watches(extra)
    return runtime, workdir


def _fires(submitted: Sequence[Command]) -> list[tuple[str, str, FileChangeKind]]:
    fired: list[tuple[str, str, FileChangeKind]] = []
    for command in submitted:
        assert command.name == RECORD_EXTERNAL_EVENT_FIRE
        assert isinstance(command.data, RecordExternalEventFire)
        source = command.data.source
        assert isinstance(source, FileEventValue)
        fired.append((str(command.data.subscription_id), source.path, source.change))
    return fired


def _agent_subscription(
    root: Path,
    *paths: str,
    changes: tuple[FileChangeKind, ...] = (FileChangeKind.CREATED,),
) -> EventSubscription:
    directory = root / "workspace"
    directory.mkdir(parents=True, exist_ok=True)
    return EventSubscription(
        filesystem_source=prepared_host_watch_source(directory),
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId("event:agent-notes"),
        owner_context_id=_CONTEXT,
        source=FileEventSource(paths=paths, changes=changes),
    )


@pytest.mark.anyio
async def test_an_agent_entry_changed_without_a_notification_fires_after_code_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(
        root, "notes.txt", "inbox/*.txt", changes=tuple(FileChangeKind)
    )
    runtime, workdir = await _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    (workdir / "inbox" / "old.txt").write_text("already here\n")
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        # What is there when the binding first looks is the baseline.
        await bindings.reconcile(_CONTEXT)
        assert runtime.submitted == []

        (workdir / "notes.txt").write_text("a note\n")
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        (workdir / "inbox" / "ignored.md").write_text("not a match\n")
        (workdir / "inbox" / "old.txt").write_text("already here, and longer\n")
        for _ in range(3):
            await _after_code_ran(bindings, runtime)
        assert sorted(_fires(runtime.submitted)) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "inbox/old.txt", FileChangeKind.MODIFIED),
            ("event:agent-notes", "notes.txt", FileChangeKind.CREATED),
        ]

        runtime.submitted.clear()
        (workdir / "notes.txt").unlink()
        for _ in range(2):
            await _after_code_ran(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "notes.txt", FileChangeKind.DELETED)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_change_the_subscription_did_not_ask_for_does_not_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    runtime, workdir = await _agent_context(
        root, extra=_agent_subscription(root, "notes.txt")
    )
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        (workdir / "notes.txt").write_text("a note\n")
        await _after_code_ran(bindings, runtime)
        (workdir / "notes.txt").write_text("a longer note\n")
        await _after_code_ran(bindings, runtime)
        (workdir / "notes.txt").unlink()
        await _after_code_ran(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "notes.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_notification_and_the_comparison_fire_an_agent_change_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    runtime, workdir = await _agent_context(
        root, extra=_agent_subscription(root, "inbox/*.txt")
    )
    (workdir / "inbox").mkdir()
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)

        # The notification arrives first, then CodeRuns settle.
        first = workdir / "inbox" / "first.txt"
        first.write_text("one\n")
        await watchers.deliver(watchers.batch({(Change.added, str(first))}))
        for _ in range(3):
            await _after_code_ran(bindings, runtime)

        # A settled CodeRun sees the change first, then its notification arrives.
        second = workdir / "inbox" / "second.txt"
        second.write_text("two\n")
        await _after_code_ran(bindings, runtime)
        await watchers.deliver(watchers.batch({(Change.added, str(second))}))

        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/first.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "inbox/second.txt", FileChangeKind.CREATED),
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_path_no_listing_holds_fires_from_a_notification_or_the_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "logs/**/*.log", "inbox/*.txt")
    runtime, workdir = await _agent_context(root, extra=subscription)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()

        deep = workdir / "logs" / "deep" / "run.log"
        deep.parent.mkdir(parents=True)
        deep.write_text("a line\n")
        # `inbox/*.txt` also matches below the directory it names, where the
        # listing of `inbox` does not reach.
        nested = workdir / "inbox" / "week" / "late.txt"
        nested.parent.mkdir(parents=True)
        nested.write_text("late\n")
        for _ in range(3):
            await _after_code_ran(bindings, runtime)
        # Where the platform offers kqueue, the kernel reports the directories
        # these patterns name and the census they run finds both files; with
        # none, only a notification fires them.
        if _KERNEL_NOTIFICATIONS:
            assert len(_fires(runtime.submitted)) == 2
        else:
            assert runtime.submitted == []

        batch = watchers.batch({(Change.added, str(deep)), (Change.added, str(nested))})
        assert {relative for _, relative, _ in batch} == {
            "logs/deep/run.log",
            "inbox/week/late.txt",
        }
        await watchers.deliver(batch)
        await bindings.reconcile(_CONTEXT)
        assert sorted(_fires(runtime.submitted)) == [
            ("event:agent-notes", "inbox/week/late.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "logs/deep/run.log", FileChangeKind.CREATED),
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_an_entry_written_before_its_subscription_is_first_read_still_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    runtime, workdir = await _agent_context(root)
    (workdir / "inbox").mkdir()
    before = workdir / "inbox" / "before.txt"
    before.write_text("written before the subscription\n")
    registered_at = time.time()
    os.utime(before, (registered_at - 60.0, registered_at - 60.0))
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)

        # The subscription commits and the code writes before the binding has
        # read the directory once on the subscription's behalf.
        await runtime.watches(
            _agent_subscription(root, "inbox/*.txt"), registered_at=registered_at
        )
        after = workdir / "inbox" / "after.txt"
        after.write_text("written after the subscription\n")
        os.utime(after, (registered_at + 1.0, registered_at + 1.0))
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)

        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/after.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_subscription_registered_after_the_first_look_gets_its_first_judgement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry written after the registration of a later subscription fires."""

    root = tmp_path.resolve()
    runtime, workdir = await _agent_context(root)
    (workdir / "second").mkdir()
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    first = _agent_subscription(root, "first/*.txt")
    second = _agent_subscription(root, "second/*.txt").model_copy(
        update={"subscription_id": SubscriptionId("event:agent-second")}
    )
    (workdir / "first").mkdir()
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)

        registered_at = time.time()
        await runtime.watches(first, registered_at=registered_at)
        await bindings.reconcile(_CONTEXT)
        await runtime.watches(second, registered_at=registered_at)
        await bindings.reconcile(_CONTEXT)

        written = workdir / "second" / "after.txt"
        written.write_text("written after the registration\n")
        os.utime(written, (registered_at + 1.0, registered_at + 1.0))
        for _ in range(3):
            await _after_code_ran(bindings, runtime)

        assert _fires(runtime.submitted) == [
            ("event:agent-second", "second/after.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


async def _restarted_binding(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscription: EventSubscription,
    *,
    registered_at: float,
    before: Mapping[str, float],
    fired: str | None = None,
) -> tuple[WatchedContext, EventSourceBindingRuntime, Path]:
    """A new Host's binding over a subscription a previous Host registered.

    `before` names what was written, and when, before the new Host opened.
    `fired` is a file the previous Host fired for.
    """

    runtime, workdir = await _agent_context(root)
    for relative, moment in before.items():
        _write_at(workdir / relative, moment)
    await runtime.watches(subscription, registered_at=registered_at)
    if fired is not None:
        await runtime.fired(subscription.subscription_id, fired, FileChangeKind.CREATED)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    return (
        runtime,
        _watch_bindings(runtime=runtime),
        workdir,
    )


def _write_at(path: Path, moment: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("an entry\n")
    os.utime(path, (moment, moment))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ((FileChangeKind.CREATED,), FileChangeKind.CREATED),
        ((FileChangeKind.MODIFIED,), FileChangeKind.MODIFIED),
        ((FileChangeKind.CREATED, FileChangeKind.MODIFIED), FileChangeKind.CREATED),
    ],
)
async def test_an_unfired_subscription_fires_once_for_an_entry_written_since_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: tuple[FileChangeKind, ...],
    expected: FileChangeKind,
) -> None:
    registered_at = time.time() - 100.0
    runtime, bindings, _ = await _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), "inbox/*.txt", changes=changes),
        registered_at=registered_at,
        before={
            "inbox/older.txt": registered_at - 60.0,
            "inbox/since.txt": registered_at + 60.0,
        },
    )
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)
        await runtime.settled()
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/since.txt", expected)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_subscription_that_already_fired_takes_the_baseline_when_first_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered_at = time.time() - 100.0
    runtime, bindings, workdir = await _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), "inbox/*.txt"),
        registered_at=registered_at,
        before={"inbox/fired.txt": registered_at + 60.0},
        fired="inbox/fired.txt",
    )
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)
        assert runtime.submitted == []

        (workdir / "inbox" / "later.txt").write_text("after the baseline\n")
        await _after_code_ran(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/later.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


async def _fires_of_a_binding(
    runtime: WatchedContext,
    bindings: EventSourceBindingRuntime,
    watchers: _Watchers,
) -> list[tuple[str, str, FileChangeKind]]:
    """What one binding's first look fires, with no notification delivered."""

    runtime.submitted.clear()
    watchers.ready = anyio.Event()
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        await _after_code_ran(bindings, runtime)
        await bindings.stop(_CONTEXT)
    return sorted(_fires(runtime.submitted))


@pytest.mark.anyio
@pytest.mark.parametrize("trails", [False, True], ids=("level", "trailing"))
@pytest.mark.parametrize("pattern", ["inbox/*.txt", "inbox/**/*.txt"])
async def test_what_changes_while_no_binding_watches_fires_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str, trails: bool
) -> None:
    """A listed and a recursive pattern, before a first and a second binding.

    The clock that stamps files may trail the Host's: Linux stamps by the tick.
    """

    if trails:
        host_ns = time.time_ns
        monkeypatch.setattr(time, "time_ns", lambda: host_ns() + 5_000_000_000)
    registered_at = time.time() - 100.0
    watchers = _Watchers()
    old = {"inbox/a/old.txt": registered_at - 60.0, "aside/a/x": registered_at - 60.0}
    runtime, bindings, workdir = await _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), pattern),
        registered_at=registered_at,
        before={**old, "inbox/old.txt": registered_at + 60.0},
        fired="inbox/old.txt" if pattern == "inbox/*.txt" else "inbox/a/old.txt",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    folder = "inbox" if pattern == "inbox/*.txt" else "inbox/a"
    for moment in ("opening", "replacing"):
        (workdir / folder / f"{moment}.txt").write_text("written\n")
        # A move keeps the modification time, which says nothing here.
        aside = workdir / "aside" / f"{moment}-moved.txt"
        _write_at(aside, registered_at - 60.0)
        aside.rename(workdir / folder / aside.name)
        assert await _fires_of_a_binding(runtime, bindings, watchers) == [
            (
                "event:agent-notes",
                f"{folder}/{moment}-moved.txt",
                FileChangeKind.CREATED,
            ),
            ("event:agent-notes", f"{folder}/{moment}.txt", FileChangeKind.CREATED),
        ]
    assert await _fires_of_a_binding(runtime, bindings, watchers) == []

    # An archived Context watches nothing: what is written then is its baseline.
    (workdir / folder / "archived.txt").write_text("written\n")
    await runtime.closes()
    runtime.time = time.time() + 1.0
    await runtime.reopens()
    assert await _fires_of_a_binding(runtime, bindings, watchers) == []

    # Written right after a reopening, by a clock one tick behind the Host's.
    await runtime.closes()
    after = workdir / folder / "reopened.txt"
    after.write_text("written\n")
    runtime.time = after.stat().st_ctime_ns / 1_000_000_000 + 0.01
    await runtime.reopens()
    assert await _fires_of_a_binding(runtime, bindings, watchers) == [
        ("event:agent-notes", f"{folder}/reopened.txt", FileChangeKind.CREATED)
    ]
    await _closed(bindings, runtime)


@pytest.mark.anyio
@pytest.mark.parametrize("pattern", ["inbox/*.txt", "inbox/**/*.txt"])
async def test_what_a_killed_binding_had_not_told_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    """A kill keeps what was stored before it, so the test puts that back."""

    registered_at = time.time() - 100.0
    watchers = _Watchers()
    folder = "inbox" if pattern == "inbox/*.txt" else "inbox/a"
    runtime, bindings, workdir = await _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(
            tmp_path.resolve(),
            pattern,
            changes=(FileChangeKind.CREATED, FileChangeKind.MODIFIED),
        ),
        registered_at=registered_at,
        before={"inbox/a/old.txt": registered_at - 60.0},
        fired=f"{folder}/earlier.txt",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    for name in ("told", "rewritten"):
        (workdir / folder / f"{name}.txt").write_text("written\n")
    assert len(await _fires_of_a_binding(runtime, bindings, watchers)) == 2
    (stored,) = tmp_path.resolve().rglob("files-read")
    before_the_kill = stored.read_text()

    (workdir / folder / "unread.txt").write_text("written while the Host ran\n")
    (workdir / folder / "rewritten.txt").write_text("written again\n")
    # Its content was told; only its attributes changed since.
    (workdir / folder / "told.txt").chmod(0o600)
    stored.write_text(before_the_kill)
    restarted = _watch_bindings(runtime=runtime)
    assert await _fires_of_a_binding(runtime, restarted, watchers) == [
        ("event:agent-notes", f"{folder}/rewritten.txt", FileChangeKind.MODIFIED),
        ("event:agent-notes", f"{folder}/unread.txt", FileChangeKind.CREATED),
    ]
    # Killed again before it could store that it told them.
    stored.write_text(before_the_kill)
    again = _watch_bindings(runtime=runtime)
    assert await _fires_of_a_binding(runtime, again, watchers) == []
    await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_file_still_settling_when_the_host_dies_is_told_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered_at = time.time() - 100.0
    watchers = _Watchers()
    runtime, _, workdir = await _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), "inbox/*.txt"),
        registered_at=registered_at,
        before={"inbox/old.txt": registered_at - 60.0},
        fired="inbox/earlier.txt",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    slow = _watch_bindings(runtime=runtime, settle_seconds=3600.0)
    async with anyio.create_task_group() as task_group:
        await slow.start(_CONTEXT, task_group)
        await slow.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        (workdir / "inbox" / "slow.txt").write_text("written\n")
        await _after_code_ran(slow, runtime)
        assert runtime.submitted == []
        await slow.stop(_CONTEXT)
    assert await _fires_of_a_binding(
        runtime, _watch_bindings(runtime=runtime), watchers
    ) == [("event:agent-notes", "inbox/slow.txt", FileChangeKind.CREATED)]
    await _closed(slow, runtime)


@pytest.mark.anyio
async def test_a_change_after_the_first_reading_of_an_unfired_subscription_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered_at = time.time() - 100.0
    runtime, bindings, workdir = await _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(
            tmp_path.resolve(), "inbox/*.txt", changes=tuple(FileChangeKind)
        ),
        registered_at=registered_at,
        before={"inbox/entry.txt": registered_at - 60.0},
    )
    entry = workdir / "inbox" / "entry.txt"
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        assert runtime.submitted == []

        entry.write_text("modified and longer\n")
        await _after_code_ran(bindings, runtime)
        entry.unlink()
        await _after_code_ran(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/entry.txt", FileChangeKind.MODIFIED),
            ("event:agent-notes", "inbox/entry.txt", FileChangeKind.DELETED),
        ]
        await _closed(bindings, runtime)


class _ArmBarrier:
    """Delay actual OS installation without fabricating its ready result."""

    def __init__(self, *, quiet: bool) -> None:
        self.reached = anyio.Event()
        self.released = anyio.Event()
        self.quiet = quiet

    def __call__(
        self, roots: tuple[NativeNotificationRoot, ...]
    ) -> NativeNotifications:
        barrier = self

        class Delayed(NativeNotifications):
            async def start(self) -> None:
                try:
                    barrier.reached.set()
                    await barrier.released.wait()
                    await super().start()
                except BaseException:
                    await self.aclose()
                    raise

            async def receive(self) -> tuple[NativeNotificationHint, ...]:
                if barrier.quiet:
                    await anyio.sleep_forever()
                    raise AssertionError("Quiet receiver resumed")
                return await super().receive()

        return Delayed(roots)


async def _installation_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, quiet: bool
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt")
    runtime, workdir = await _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    barrier = _ArmBarrier(quiet=quiet)
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", barrier
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await barrier.reached.wait()
        assert runtime.submitted == []
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        barrier.released.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not runtime.submitted:
                await anyio.sleep(0.01)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_write_before_native_installation_fires_even_if_hints_are_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _installation_window(tmp_path, monkeypatch, quiet=True)


@pytest.mark.anyio
async def test_real_native_installation_closes_the_prearming_write_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _installation_window(tmp_path, monkeypatch, quiet=False)


@pytest.mark.anyio
async def test_a_failed_notifier_costs_the_context_its_watcher_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt")
    runtime, workdir = await _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()

    attempted = anyio.Event()

    class FailedNotifications(NativeNotifications):
        async def start(self) -> None:
            await super().start()
            await self.aclose()
            attempted.set()
            raise OSError("Native notification installation failed")

    tell_every_outage(monkeypatch)
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        FailedNotifications,
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await attempted.wait()
        await runtime.settled()
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        await _after_code_ran(bindings, runtime)
        stated = [
            command
            for command in runtime.submitted
            if command.name == RECORD_SOURCE_FAILURE
        ]
        assert [
            RecordSourceFailure.model_validate(command.data).handling
            for command in stated
        ] == [SourceHandling.UNAVAILABLE]
        assert _fires(
            [command for command in runtime.submitted if command not in stated]
        ) == [("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_an_idle_native_watcher_performs_no_timed_filesystem_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt")
    runtime, workdir = await _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    counted = count_path_calls(monkeypatch, "resolve", "is_dir", "exists", "stat")
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        await runtime.settled()
        assert counted.total() > 0
        counted.reset()
        for _ in range(3):
            await runtime.settled()
        assert counted.total() == 0
        assert runtime.submitted == []
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        await _after_code_ran(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_directory_over_the_limit_follows_a_notification_or_the_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt", "notes.txt")
    runtime, workdir = await _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    for index in range(4):
        (workdir / "inbox" / f"old-{index}.txt").write_text("old\n")
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.COMPARED_DIRECTORY_ENTRY_LIMIT", 3
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        hit = workdir / "inbox" / "hit.txt"
        hit.write_text("a match\n")
        for _ in range(3):
            await _after_code_ran(bindings, runtime)
        # The comparison does not hold this directory; where the platform
        # offers kqueue the kernel's notification for it runs the census.
        assert len(runtime.submitted) == (1 if _KERNEL_NOTIFICATIONS else 0)

        batch = watchers.batch({(Change.added, str(hit))})
        assert {relative for _, relative, _ in batch} == {"inbox/hit.txt"}
        await watchers.deliver(batch)
        await bindings.reconcile(_CONTEXT)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


class _WriteBetweenCensuses(_Watchers):
    """Write a file after a starting watcher's first census, before its second."""

    def __init__(self, write: Path) -> None:
        super().__init__()
        self.write = write

    def __call__(
        self, roots: tuple[NativeNotificationRoot, ...]
    ) -> NativeNotifications:
        owner = self

        class Writing(_QuietNotifications):
            censuses = 0

            async def start(self) -> None:
                await super().start()
                owner.roots = roots

            def retain_directories(self, paths: frozenset[tuple[str, str]]) -> None:
                super().retain_directories(paths)
                self.censuses += 1
                if self.censuses == 1:
                    owner.write.parent.mkdir(parents=True, exist_ok=True)
                    owner.write.write_text("a line\n")
                    # A busy Host reaches this census well after the
                    # subscription was registered.
                    later = time.time() + 60.0
                    os.utime(owner.write, (later, later))

            async def receive(self) -> tuple[NativeNotificationHint, ...]:
                owner.ready.set()
                if owner.processed is not None:
                    owner.processed.set()
                hints, owner.processed = await owner.receive_hints.receive()
                return hints

        return Writing(roots)


@pytest.mark.anyio
async def test_a_write_between_start_up_censuses_fires_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write while the first watcher starts fires once, whatever reports it.

    The write lands after the first census and before the second. The Host was
    open by then, so the recursive pattern's first reading owes it, although
    the subscription had fired before; the notification that arrives later
    for the same write adds nothing. The compared pattern fires from the
    comparison.
    """

    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "logs/**/*.log", "logs/*.log")
    runtime, workdir = await _agent_context(root)
    await runtime.watches(subscription, registered_at=time.time() - 100.0)
    await runtime.fired(
        subscription.subscription_id, "logs/first.log", FileChangeKind.CREATED
    )
    (workdir / "logs").mkdir()
    deep = workdir / "logs" / "deep" / "run.log"
    shallow = workdir / "logs" / "top.log"
    watchers = _WriteBetweenCensuses(deep)
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        assert await _fired_once(runtime) == [
            ("event:agent-notes", "logs/deep/run.log", FileChangeKind.CREATED)
        ]

        runtime.submitted.clear()
        shallow.write_text("a line\n")
        await _after_code_ran(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "logs/top.log", FileChangeKind.CREATED)
        ]

        runtime.submitted.clear()
        await watchers.deliver(watchers.batch({(Change.added, str(deep))}))
        assert runtime.submitted == []
        await _closed(bindings, runtime)


async def _fired_once(runtime: WatchedContext) -> list[tuple[str, str, FileChangeKind]]:
    """What has fired once a due file's submission, from any trigger, lands."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not runtime.submitted:
            await anyio.sleep(0.01)
    await runtime.settled()
    return _fires(runtime.submitted)


class _Clock:
    """The binding's clock, moved only by the test."""

    def __init__(self) -> None:
        self.time = 0.0

    def __call__(self) -> float:
        return self.time


async def _settling_binding(
    root: Path,
    pattern: str,
    task_group: anyio.abc.TaskGroup,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settle_seconds: float,
    clock=time.monotonic,
):
    subscription = _agent_subscription(
        root, pattern, changes=(FileChangeKind.CREATED, FileChangeKind.MODIFIED)
    )
    runtime, workdir = await _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(
        runtime=runtime,
        settle_seconds=settle_seconds,
        clock=clock,
    )
    await bindings.start(_CONTEXT, task_group)
    await bindings.reconcile(_CONTEXT)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await watchers.ready.wait()
    return bindings, runtime, watchers, workdir


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("pattern", "notified"),
    [("inbox/*.txt", False), ("**/*.txt", True)],
    ids=["compared", "notification-only"],
)
async def test_a_file_written_in_chunks_fires_once_after_its_last_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str, notified: bool
) -> None:
    clock = _Clock()
    async with anyio.create_task_group() as task_group:
        bindings, runtime, watchers, workdir = await _settling_binding(
            tmp_path.resolve(),
            pattern,
            task_group,
            monkeypatch,
            settle_seconds=2.0,
            clock=clock,
        )
        written = workdir / "inbox" / "report.txt"

        async def write(chunk: str, change: Change) -> None:
            with written.open("a") as stream:
                stream.write(chunk)
            if notified:
                await watchers.deliver(watchers.batch({(change, str(written))}))
            await _after_code_ran(bindings, runtime)

        # Each chunk lands within the window of the one before it, and the
        # whole write takes longer than the window.
        await write("first chunk\n", Change.added)
        for _ in range(3):
            clock.time += 1.5
            await write("another chunk\n", Change.modified)
            assert runtime.submitted == []
        # Still within the window of the last write.
        clock.time += 1.5
        await _after_code_ran(bindings, runtime)
        assert runtime.submitted == []

        clock.time += 1.0
        await _after_code_ran(bindings, runtime)
        for _ in range(2):
            clock.time += 5.0
            await _after_code_ran(bindings, runtime)
        assert await _fired_once(runtime) == [
            ("event:agent-notes", "inbox/report.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
async def test_a_file_that_keeps_growing_fires_only_once_it_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock()
    async with anyio.create_task_group() as task_group:
        bindings, runtime, _, workdir = await _settling_binding(
            tmp_path.resolve(),
            "inbox/*.txt",
            task_group,
            monkeypatch,
            settle_seconds=2.0,
            clock=clock,
        )
        log = workdir / "inbox" / "service.txt"
        log.write_text("started\n")
        await _after_code_ran(bindings, runtime)
        for line in range(20):
            clock.time += 1.0
            with log.open("a") as stream:
                stream.write(f"line {line}\n")
            await _after_code_ran(bindings, runtime)
        assert runtime.submitted == []

        clock.time += 2.0
        await _after_code_ran(bindings, runtime)
        assert await _fired_once(runtime) == [
            ("event:agent-notes", "inbox/service.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


@pytest.mark.anyio
@pytest.mark.parametrize("arrival", ["written", "renamed"])
async def test_a_file_that_arrives_whole_fires_once_with_no_later_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    async with anyio.create_task_group() as task_group:
        bindings, runtime, _, workdir = await _settling_binding(
            tmp_path.resolve(),
            "inbox/*.txt",
            task_group,
            monkeypatch,
            settle_seconds=0.2,
        )
        arrived = workdir / "inbox" / "done.txt"
        if arrival == "written":
            arrived.write_text("all of it\n")
        else:
            partial = workdir / "done.part"
            partial.write_text("all of it\n")
            partial.rename(arrived)
        # The one moment that sees it; only the binding's own timer follows.
        await _after_code_ran(bindings, runtime)
        await _fired_once(runtime)
        # Several windows later, still that one fire.
        await anyio.sleep(0.6)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/done.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)


def _tree(workdir: Path, directories: int, files: int) -> None:
    for index in range(directories):
        directory = workdir / "tree" / f"s{index}"
        directory.mkdir(parents=True)
        for name in range(files):
            (directory / f"f{name}.dat").write_text("x")


@pytest.mark.anyio
async def test_a_census_of_a_large_tree_lets_other_tasks_run_while_it_walks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "**/*.txt")
    runtime, workdir = await _agent_context(root, extra=subscription)
    _tree(workdir, 40, 25)
    flat = workdir / "flat"
    flat.mkdir()
    for name in range(1000):
        (flat / f"f{name}.dat").write_text("x")
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    # How many turns another task took while the censuses had armed each
    # number of directories, and the most they armed between two such turns.
    turns: Counter[int] = Counter()
    most_between_turns = 0

    async def heartbeat() -> None:
        nonlocal most_between_turns
        last = 0
        while True:
            armed = len(watchers.armed)
            most_between_turns = max(most_between_turns, armed - last)
            last = armed
            turns[armed] += 1
            await checkpoint()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(heartbeat)
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()

        # Every directory is listed apart: at most one between two turns.
        assert most_between_turns == 1
        # A directory of 1,000 entries is read over many turns, not in one.
        listed_flat = next(
            index
            for index, (_, relative) in enumerate(watchers.armed)
            if relative == "flat"
        )
        assert turns[listed_flat + 1] >= 1000 // 100

        # The census still reads the whole tree.
        added = workdir / "tree" / "s17" / "added.txt"
        added.write_text("found\n")
        await watchers.deliver(watchers.batch({(Change.added, str(added))}))
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "tree/s17/added.txt", FileChangeKind.CREATED)
        ]
        await _closed(bindings, runtime)
        task_group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_hint_reads_again_only_the_directories_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "**/*.txt")
    runtime, workdir = await _agent_context(root, extra=subscription)
    _tree(workdir, 12, 4)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    every_directory = {"", "tree", *(f"tree/s{index}" for index in range(12))}

    def listed() -> set[str]:
        # The resident-content watch arms its root at every census.
        return {relative for _, relative in watchers.armed if relative}

    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        # The start-up may still owe a census of the whole tree. It reads on
        # worker threads, and the next hint is handled only after it.
        await watchers.deliver(set())
        assert {relative for _, relative in watchers.armed} == every_directory

        # A file in one directory: that directory is listed again, alone.
        watchers.armed.clear()
        written = workdir / "tree" / "s7" / "note.txt"
        written.write_text("one\n")
        await watchers.deliver(watchers.batch({(Change.added, str(written))}))
        await runtime.settled()
        assert listed() == {"tree/s7"}

        # A directory arriving with a file in it: its tree is read too.
        watchers.armed.clear()
        arrived = workdir / "tree" / "s7" / "deep" / "late.txt"
        arrived.parent.mkdir()
        arrived.write_text("two\n")
        await watchers.deliver(
            watchers.batch(
                {(Change.added, str(arrived.parent)), (Change.added, str(arrived))}
            )
        )
        await runtime.settled()
        assert listed() == {"tree/s7", "tree/s7/deep"}
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "tree/s7/note.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "tree/s7/deep/late.txt", FileChangeKind.CREATED),
        ]

        # A hint naming nothing reads the whole tree again.
        watchers.armed.clear()
        elsewhere = workdir / "tree" / "s2" / "other.txt"
        elsewhere.write_text("three\n")
        await watchers.deliver_hints((NativeNotificationHint(None),))
        await runtime.settled()
        assert listed() == (every_directory | {"tree/s7/deep"}) - {""}
        assert _fires(runtime.submitted)[-1] == (
            "event:agent-notes",
            "tree/s2/other.txt",
            FileChangeKind.CREATED,
        )
        await _closed(bindings, runtime)
