"""What cannot be read about a watch is told, and is no sign of a removed file."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.source_delays import DrivenClock, record_source_delays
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
from perdura.app.source_retries import LASTING_SECONDS
from perdura.app.source_supervision import state_source_failure
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotifications,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.events.subscription_reads import unavailable_file_events
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.now import ContextNow
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_CONTEXT = ContextId("context-unread-watch")


class _Asked(NativeNotifications):
    """The real watcher, which reports only what a test tells it to."""

    ready: anyio.Event
    asks: anyio.Event

    async def receive(self) -> tuple[NativeNotificationHint, ...]:
        type(self).ready.set()
        await type(self).asks.wait()
        type(self).ready = anyio.Event()
        type(self).asks = anyio.Event()
        # A coalesced report names nothing, so all is read again.
        return (NativeNotificationHint(None, None, None),)


async def _read_again() -> None:
    _Asked.asks.set()
    await anyio.lowlevel.checkpoint()
    await _watching()


async def _watching() -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not _Asked.ready.is_set() or _Asked.asks.is_set():
            await anyio.sleep(0.01)


def _watch(name: str, directory: Path) -> EventSubscription:
    return EventSubscription(
        filesystem_source=prepared_host_watch_source(directory),
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId(name),
        owner_context_id=_CONTEXT,
        source=FileEventSource(
            directory=str(directory),
            paths=("**/*.log",),
            changes=(FileChangeKind.CREATED, FileChangeKind.DELETED),
        ),
    )


def _told(runtime: WatchedContext) -> list[SourceHandling]:
    return [
        RecordSourceFailure.model_validate(command.data).handling
        for command in runtime.submitted
        if command.name == RECORD_SOURCE_FAILURE
    ]


def _fired(runtime: WatchedContext) -> list[tuple[str, FileChangeKind]]:
    fired = []
    for command in runtime.submitted:
        if command.name == RECORD_EXTERNAL_EVENT_FIRE:
            assert isinstance(command.data, RecordExternalEventFire)
            assert isinstance(command.data.source, FileEventValue)
            fired.append((command.data.source.path, command.data.source.change))
    return fired


async def _until(what: str, holds) -> None:
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not holds():
                await anyio.sleep(0.01)
    except TimeoutError:
        raise AssertionError(what) from None


@asynccontextmanager
async def _watched(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *folders: Path,
    clock: DrivenClock | None = None,
) -> AsyncIterator[
    tuple[WatchedContext, EventSourceBindingRuntime, FileWatchAuthority]
]:
    _Asked.ready, _Asked.asks = anyio.Event(), anyio.Event()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", _Asked
    )
    if clock is None:
        record_source_delays(monkeypatch, seconds=0.05)
    runtime = await open_watched_context(root, _CONTEXT)
    for folder in folders:
        await runtime.watches(_watch(folder.name, folder))
    authority = file_watch_authority(runtime, root)
    bindings = EventSourceBindingRuntime(
        runtime=runtime, file_sources=authority, settle_seconds=0.0
    )
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await _watching()
        yield runtime, bindings, authority
        await bindings.close()
    await runtime.close()


def _logs(root: Path, name: str) -> Path:
    folder = root / "workspace" / name
    (folder / "deep").mkdir(parents=True)
    (folder / "deep" / "run.log").write_text("a line\n")
    return folder


async def test_a_failed_read_of_the_authority_removes_no_file_and_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    folder = _logs(root, "logs")
    async with _watched(root, monkeypatch, folder) as (runtime, _bindings, authority):
        policy = authority.configurations.runtime_file_policy
        failures = [OSError("the policy cannot be read")] * 2

        async def fails_twice(state: ContextNow) -> CurrentFilePolicy:
            if failures:
                raise failures.pop()
            return await policy(state)

        monkeypatch.setattr(
            authority.configurations, "runtime_file_policy", fails_twice
        )
        _Asked.asks.set()
        await _until("the read to fail", lambda: not failures)
        await _watching()
        (folder / "deep" / "later.log").write_text("another\n")
        await _read_again()
        await _until("the new file to be told", lambda: _fired(runtime))
        await runtime.settled()

        assert _fired(runtime) == [("deep/later.log", FileChangeKind.CREATED)]
        assert _told(runtime) == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED]


async def test_what_an_unreadable_folder_held_is_still_known_when_it_reads_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    folder = _logs(root, "logs")
    closed = folder / "deep" / "closed"
    closed.mkdir()
    (closed / "run.log").write_text("a line\n")
    async with _watched(root, monkeypatch, folder) as (runtime, _bindings, _authority):
        closed.chmod(0)
        try:
            await _read_again()
            await runtime.settled()
        finally:
            closed.chmod(0o700)
        assert _fired(runtime) == []

        (closed / "run.log").unlink()
        await _read_again()
        await runtime.settled()
        assert _fired(runtime) == [("deep/closed/run.log", FileChangeKind.DELETED)]


async def test_a_replaced_folder_is_told_and_the_other_is_watched_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    kept, replaced = _logs(root, "kept"), _logs(root, "replaced")
    async with _watched(root, monkeypatch, kept, replaced) as (
        runtime,
        bindings,
        _authority,
    ):
        aside = replaced.rename(root / "aside")
        replaced.mkdir()
        await runtime.code_ran()
        await bindings.reconcile(_CONTEXT)
        await _until("the Agent to be told", lambda: _told(runtime))
        [told] = [c.data for c in runtime.submitted if c.name == RECORD_SOURCE_FAILURE]
        fact = RecordSourceFailure.model_validate(told)
        assert (fact.source.name, str(replaced) in fact.reason) == ("replaced", True)
        await _watching()
        (kept / "deep" / "later.log").write_text("another\n")
        await _read_again()
        await runtime.settled()
        assert _fired(runtime) == [("deep/later.log", FileChangeKind.CREATED)]
        assert _told(runtime) == [SourceHandling.UNAVAILABLE]

        replaced.rmdir()
        aside.rename(replaced)
        await _until("the Agent to be told again", lambda: len(_told(runtime)) == 2)
        assert _told(runtime) == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED]


async def test_a_host_that_died_while_a_watch_was_unavailable_ends_the_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    folder = _logs(root, "logs")
    runtime = await open_watched_context(root, _CONTEXT)
    await runtime.watches(_watch("logs", folder))
    for name in ("", "logs"):
        await state_source_failure(
            runtime,
            context_id=_CONTEXT,
            source=SourceIdentity(kind=SourceKind.FILE_EVENTS, name=name),
            handling=SourceHandling.UNAVAILABLE,
            occurrence="before",
            reason="It is down.",
        )
    bindings = EventSourceBindingRuntime(
        runtime=runtime,
        file_sources=file_watch_authority(runtime, root),
        settle_seconds=0.0,
    )
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await _until("both to be ended", lambda: len(_told(runtime)) == 4)
        await bindings.close()
    assert await runtime.read(_CONTEXT, unavailable_file_events) == frozenset()
    await runtime.close()


async def test_a_watched_folder_that_is_not_there_is_no_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    kept, absent = _logs(root, "kept"), _logs(root, "absent")
    aside = root / "aside"
    async with _watched(root, monkeypatch, kept, absent) as (runtime, bindings, _):
        absent.rename(aside)
        await runtime.code_ran()
        await bindings.reconcile(_CONTEXT)
        await _watching()
        await runtime.settled()
        assert _told(runtime) == []


async def test_a_watch_the_permissions_refuse_is_told_until_they_allow_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    kept, refused = _logs(root, "kept"), _logs(root, "refused")
    async with _watched(root, monkeypatch, kept, refused) as (
        runtime,
        bindings,
        authority,
    ):
        policy = authority.configurations.runtime_file_policy

        async def protects(state: ContextNow) -> CurrentFilePolicy:
            allowed = await policy(state)
            lineage = allowed.lineage.model_copy(
                update={"protected_read_roots": (str(refused),)}
            )
            return allowed.model_copy(update={"lineage": lineage})

        with monkeypatch.context() as revoked:
            revoked.setattr(authority.configurations, "runtime_file_policy", protects)
            await runtime.code_ran()
            await bindings.reconcile(_CONTEXT)
            await _until("the Agent to be told", lambda: _told(runtime))
            await _watching()
            (kept / "deep" / "later.log").write_text("another\n")
            await _read_again()
            await runtime.settled()
        [told] = [c.data for c in runtime.submitted if c.name == RECORD_SOURCE_FAILURE]
        fact = RecordSourceFailure.model_validate(told)
        assert (fact.source.name, str(refused) in fact.reason) == ("refused", True)
        assert _fired(runtime) == [("deep/later.log", FileChangeKind.CREATED)]

        await _until("the Agent to be told again", lambda: len(_told(runtime)) == 2)
        assert _told(runtime) == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED]


async def test_a_person_sees_a_short_outage_and_the_agent_is_told_of_a_lasting_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    folder = _logs(root, "logs")
    clock = DrivenClock(monkeypatch, retry_after=0.02)
    async with _watched(root, monkeypatch, folder, clock=clock) as (
        runtime,
        _bindings,
        authority,
    ):
        policy = authority.configurations.runtime_file_policy
        failing = False
        failures: list[float] = []

        async def fails(state: ContextNow) -> CurrentFilePolicy:
            if failing:
                failures.append(clock.now)
                raise OSError("the policy cannot be read")
            return await policy(state)

        async def fail_again() -> None:
            failures.clear()
            await _until("the reads to fail", lambda: len(failures) > 2)

        async def be_back() -> None:
            await _until("the watch", lambda: not authority.unheard(_CONTEXT))
            await _watching()

        monkeypatch.setattr(authority.configurations, "runtime_file_policy", fails)
        failing = True
        _Asked.asks.set()
        await fail_again()
        assert authority.unheard(_CONTEXT) == {""}
        failing = False
        await be_back()
        assert _told(runtime) == []

        failing = True
        _Asked.asks.set()
        await fail_again()
        assert _told(runtime) == []
        clock.now += LASTING_SECONDS
        await _until("the outage to be told", lambda: _told(runtime))
        await fail_again()
        assert _told(runtime) == [SourceHandling.UNAVAILABLE]
        failing = False
        await be_back()
        await _until("the end to be told", lambda: len(_told(runtime)) > 1)
        assert _told(runtime) == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED]
