"""A file that arrives at any moment of its watch is told once.

FSEvents can lose a notification without saying so. On macOS the watcher here
therefore delivers none, and only the kernel's directory notifications and the
binding's own readings can find the file. Where a test asks for names, it reports
each file by name and nothing else does, as inotify on Linux.
"""

from __future__ import annotations

import os
import select
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.quiet_kernel_queue import KERNEL_NOTIFICATIONS, quiet_kernel_queue
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.source_delays import record_source_delays
from helpers.watched_context import WatchedContext, open_watched_context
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
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.now import ContextNow
from perdura.primitive.identities import ContextId
from watchfiles import Change

pytestmark = pytest.mark.anyio

_CONTEXT = ContextId("context-every-moment")
# More than a watch takes to start.
_READINGS = 6
# How long one of many held moments may take to tell its files.
_TOLD_SECONDS = 10.0


class _Watcher(NativeNotifications):
    """The real watcher, whose reports are lost where the kernel makes up for it."""

    ready: anyio.Event
    after_census: Callable[[], None]
    names: tuple[NativeNotificationHint, ...] | None
    named: anyio.Event
    token: str | None

    def __init__(self, roots: tuple[NativeNotificationRoot, ...]) -> None:
        super().__init__(roots)
        type(self).token = roots[0].token

    @classmethod
    def report(cls, change: Change, *files: str) -> None:
        """Name each file where the test asked for names and the kernel gives none."""

        if cls.names is not None and cls.token is not None:
            cls.names += tuple(
                NativeNotificationHint(cls.token, file, change) for file in files
            )
            cls.named.set()

    def retain_directories(self, paths: frozenset[tuple[str, str]]) -> None:
        super().retain_directories(paths)
        type(self).after_census()

    async def receive(self) -> tuple[NativeNotificationHint, ...]:
        cls = type(self)
        cls.ready.set()
        if cls.names is not None:
            await cls.named.wait()
            cls.named = anyio.Event()
            names, cls.names = cls.names, ()
            return names
        if KERNEL_NOTIFICATIONS:
            await anyio.sleep_forever()
        return await super().receive()


def _fired(runtime: WatchedContext) -> list[str]:
    fired = []
    for command in runtime.submitted:
        if command.name == RECORD_EXTERNAL_EVENT_FIRE:
            assert isinstance(command.data, RecordExternalEventFire)
            assert isinstance(command.data.source, FileEventValue)
            fired.append(command.data.source.path)
    return sorted(fired)


async def _until_fired(runtime: WatchedContext, count: int) -> list[str]:
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while len(_fired(runtime)) < count:
            await anyio.sleep(0.01)
    await runtime.settled()
    return _fired(runtime)


@asynccontextmanager
async def _watched(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    named: bool = False,
    pattern: str = "*.csv",
) -> AsyncIterator[
    tuple[WatchedContext, EventSourceBindingRuntime, FileWatchAuthority, Path]
]:
    """A watch for `*.csv` below a folder, which holds `nightly/` from before."""

    _Watcher.ready = anyio.Event()
    _Watcher.after_census = staticmethod(lambda: None)
    _Watcher.named = anyio.Event()
    _Watcher.token = None
    _Watcher.names = () if named and KERNEL_NOTIFICATIONS else None
    if named:
        quiet_kernel_queue(monkeypatch)
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", _Watcher
    )
    record_source_delays(monkeypatch, seconds=0.02)
    folder = root / "workspace" / "Downloads"
    (folder / "nightly").mkdir(parents=True)
    for old in (folder / "old.csv", folder / "nightly" / "old.csv"):
        old.write_text("from before\n")
        os.utime(old, (time.time() - 60.0, time.time() - 60.0))
    runtime = await open_watched_context(root, _CONTEXT)
    authority = file_watch_authority(runtime, root)
    bindings = EventSourceBindingRuntime(
        runtime=runtime, file_sources=authority, settle_seconds=0.0
    )
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        # What is written just before a registration counts as written after it.
        await anyio.sleep(0.05)
        await runtime.watches(
            EventSubscription(
                filesystem_source=prepared_host_watch_source(folder),
                origin=EventSubscriptionOrigin.AGENT,
                subscription_id=SubscriptionId("export"),
                owner_context_id=_CONTEXT,
                source=FileEventSource(
                    directory=str(folder),
                    paths=(pattern,),
                    changes=(FileChangeKind.CREATED, FileChangeKind.DELETED),
                ),
            ),
            registered_at=time.time(),
        )
        yield runtime, bindings, authority, folder
        await bindings.close()
    await runtime.close()


async def test_a_refused_listing_is_retried_without_another_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _watched(tmp_path, monkeypatch, named=True, pattern="**/*.txt") as (
        runtime,
        bindings,
        _,
        folder,
    ):
        watched: set[tuple[str, str]] = set()
        ready = anyio.Event()
        hints, receive = anyio.create_memory_object_stream[NativeNotificationHint](1)

        class Notifications(NativeNotifications):
            def __init__(self, roots: tuple[NativeNotificationRoot, ...]) -> None:
                pass

            async def start(self) -> None:
                pass

            async def aclose(self) -> None:
                pass

            def watch_directory(
                self, token: str, relative: str, descriptor: int
            ) -> None:
                watched.add((token, relative))

            def retain_directories(self, paths: frozenset[tuple[str, str]]) -> None:
                watched.intersection_update(paths)

            async def receive(self) -> tuple[NativeNotificationHint, ...]:
                ready.set()
                return (await receive.receive(),)

        monkeypatch.setattr(
            "perdura.infra.runtime.event_source_binding.NativeNotifications",
            Notifications,
        )
        inbox = folder / "inbox"
        inbox.mkdir()
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ready.wait()
        [(token, _)] = [path for path in watched if path[1] == "inbox"]
        listing = os.listdir
        inode = inbox.stat().st_ino
        refused = False

        def once(directory: int) -> list[str]:
            nonlocal refused
            if not refused and os.fstat(directory).st_ino == inode:
                refused = True
                raise PermissionError("listing refused")
            return listing(directory)

        monkeypatch.setattr(os, "listdir", once)
        (inbox / "a.txt").write_text("one")
        await hints.send(NativeNotificationHint(token, "inbox/a.txt", Change.added))
        assert await _until_fired(runtime, 1) == ["inbox/a.txt"]
        assert refused
        assert (token, "inbox") in watched
        (inbox / "b.txt").write_text("two")
        await hints.send(NativeNotificationHint(token, "inbox/b.txt", Change.added))
        assert await _until_fired(runtime, 2) == ["inbox/a.txt", "inbox/b.txt"]


async def _watching() -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await _Watcher.ready.wait()


@pytest.mark.skipif(not KERNEL_NOTIFICATIONS, reason="the watcher loses no report")
async def test_a_file_that_lands_behind_any_reading_of_its_watch_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file is written behind each reading, which ends after the kernel's report.

    The start takes the first of these readings and each of the others is taken
    for the file behind the one before it.
    """

    reported = anyio.Event()
    new_queue = select.kqueue

    class Queue:
        def __init__(self) -> None:
            self._queue = new_queue()

        def control(self, *asked: object) -> list[select.kevent]:
            events = self._queue.control(*asked)
            if events:
                reported.set()
            return events

        def fileno(self) -> int:
            return self._queue.fileno()

        def close(self) -> None:
            self._queue.close()

    monkeypatch.setattr(select, "kqueue", Queue)
    written: list[str] = []
    held = False
    async with _watched(tmp_path.resolve(), monkeypatch) as (
        runtime,
        bindings,
        _authority,
        folder,
    ):
        read = runtime.read

        def write() -> None:
            nonlocal reported, held
            if len(written) == _READINGS:
                return
            reported = anyio.Event()
            held = True
            name = f"nightly/{len(written)}.csv"
            (folder / name).write_text("date,amount\n")
            written.append(name)

        async def late(*asked: object) -> object:
            nonlocal held
            if held:
                held = False
                # A folder the kernel does not watch yet reports nothing.
                with anyio.move_on_after(0.3):
                    await reported.wait()
            return await read(*asked)

        monkeypatch.setattr(runtime, "read", late)
        _Watcher.after_census = staticmethod(write)
        await bindings.reconcile(_CONTEXT)
        await _watching()
        assert await _until_fired(runtime, _READINGS) == [
            f"nightly/{reading}.csv" for reading in range(_READINGS)
        ]


async def _with_one_failed_read(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    failing: int,
    watched: bool,
    refused: bool,
    named: bool,
) -> tuple[bool, list[str], list[str]]:
    """Whether read `failing` of the policy was made, what fired and what is owed."""

    reads = 0
    # A listing of the folder reads the first, only a census reads the second.
    owed = ["export.csv", "nightly/export.csv"]
    async with _watched(root, monkeypatch, named=named) as (
        runtime,
        bindings,
        authority,
        folder,
    ):
        policy = authority.configurations.runtime_file_policy

        async def fails_once(state: ContextNow) -> CurrentFilePolicy:
            nonlocal reads
            reads += 1
            if reads == failing:
                for name in ("next.csv", "nightly/next.csv"):
                    (folder / name).write_text("date\n")
                    owed.append(name)
                _Watcher.report(Change.added, "next.csv", "nightly/next.csv")
                if not refused:
                    raise OSError("the policy cannot be read")
                allowed = await policy(state)
                lineage = allowed.lineage.model_copy(
                    update={"protected_read_roots": (str(folder),)}
                )
                return allowed.model_copy(update={"lineage": lineage})
            return await policy(state)

        if watched:
            await bindings.reconcile(_CONTEXT)
            await _watching()
            await runtime.settled()
        monkeypatch.setattr(authority.configurations, "runtime_file_policy", fails_once)
        for name in tuple(owed):
            (folder / name).write_text("date,amount\n")
        if watched:
            _Watcher.report(Change.added, *owed)
            # Before its first reading nobody knows of a file that goes.
            for name in ("old.csv", "nightly/old.csv"):
                (folder / name).unlink()
                owed.append(name)
            _Watcher.report(Change.deleted, "old.csv", "nightly/old.csv")
        await bindings.reconcile(_CONTEXT)
        with anyio.move_on_after(_TOLD_SECONDS):
            # The read that fails can be one of the last, which adds to `owed`.
            await runtime.settled()
            while len(_fired(runtime)) < len(owed):
                await anyio.sleep(0.01)
                await runtime.settled()
        await runtime.settled()
        return reads >= failing, _fired(runtime), sorted(owed)


@pytest.mark.parametrize("named", [False, True], ids=("unnamed", "named"))
@pytest.mark.parametrize("refused", [False, True], ids=("unreadable", "refused"))
@pytest.mark.parametrize("watched", [False, True], ids=("starting", "running"))
async def test_a_file_is_told_once_although_any_one_read_of_its_watch_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    watched: bool,
    refused: bool,
    named: bool,
) -> None:
    """Each read of the policy fails in its turn, and another file lands then.

    One that raises stops the watch as a whole, one that refuses the folder
    only this subscription.
    """

    wrong: dict[int, list[str]] = {}
    failing, failed = 0, True
    while failed:
        failing += 1
        root = tmp_path.resolve() / str(failing)
        root.mkdir()
        with monkeypatch.context() as patched:
            failed, fired, owed = await _with_one_failed_read(
                root,
                patched,
                failing=failing,
                watched=watched,
                refused=refused,
                named=named,
            )
        if fired != owed:
            wrong[failing] = fired
    assert failing > 3
    assert wrong == {}


async def test_a_file_moved_in_before_the_first_reading_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move keeps the modification time, which can be older than the watch."""

    async with _watched(tmp_path.resolve(), monkeypatch) as (
        runtime,
        bindings,
        _authority,
        folder,
    ):
        for place in ("export.csv", "nightly/export.csv"):
            aside = tmp_path / "aside.csv"
            aside.write_text("date,amount\n")
            os.utime(aside, (time.time() - 3600.0, time.time() - 3600.0))
            aside.rename(folder / place)
        await bindings.reconcile(_CONTEXT)
        await _watching()
        assert await _until_fired(runtime, 2) == ["export.csv", "nightly/export.csv"]
