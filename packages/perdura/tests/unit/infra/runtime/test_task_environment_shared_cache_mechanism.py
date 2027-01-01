"""The addressing, locking, and publication rules a shared entry relies on.

These hold without building anything, so they are proved without `uv`: the real
seeded-environment coverage lives in
`tests/integration/runtime/test_task_environment_lifecycle.py`.
"""

from __future__ import annotations

import fcntl
import os
import sys
import threading
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from helpers.held_loop_clock import held_loop_clock
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.workdir import runtime_environment_root
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderStop,
    bind_provider_stop,
)
from perdura.infra.config.host_environment import (
    PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV,
)
from perdura.infra.persistence.context.layout import context_runtime_root
from perdura.infra.persistence.instance.store_layout import (
    instance_task_environments_root,
)
from perdura.infra.process.managed_process import ProcessOutput
from perdura.infra.runtime.execution import task_environment_cache as cache_module
from perdura.infra.runtime.execution.task_environment import (
    SealedRuntime,
    TaskEnvironmentManager,
    TaskEnvironmentSeed,
    TaskEnvironmentSeedIdentity,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SealedRuntimeBound,
    SharedTaskEnvironmentCache,
    remove_tree,
    seal_read_only,
    shared_build,
    shared_task_environment_cache,
    shared_task_environment_cache_key,
)
from perdura.kernel.execution.sandbox_errors import TaskEnvironmentUnavailable
from perdura.primitive.identities import ContextId

_LOCK_PROBE = """
import fcntl
import sys

handle = open(sys.argv[1], "ab")
try:
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.stdout.write("held")
else:
    sys.stdout.write("free")
"""


def _identity(perdura: str, perdura_abi: str) -> TaskEnvironmentSeedIdentity:
    return TaskEnvironmentSeedIdentity(
        perdura=perdura * 64,
        perdura_abi=perdura_abi * 64,
    )


def test_one_identity_addresses_one_entry_and_a_changed_one_addresses_another() -> None:
    """The key separates identities, so a changed source never overwrites."""
    first = _identity("a", "b")
    same = _identity("a", "b")
    changed_source = _identity("c", "b")

    assert shared_task_environment_cache_key(first) == (
        shared_task_environment_cache_key(same)
    )
    assert shared_task_environment_cache_key(first) != (
        shared_task_environment_cache_key(changed_source)
    )


def test_two_identities_never_wait_on_each_other(tmp_path: Path) -> None:
    """The build lock is per identity, never one mutex over the cache root."""
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    first = _identity("a", "b")
    second = _identity("c", "d")

    async def hold_and_probe() -> tuple[str, str]:
        async with cache.build_lock(first):
            root = cache.root
            key_first = shared_task_environment_cache_key(first)
            key_second = shared_task_environment_cache_key(second)
            (root / f"{key_second}.lock").touch()
            return (
                await _probe_lock(root / f"{key_first}.lock"),
                await _probe_lock(root / f"{key_second}.lock"),
            )

    own_lock, other_lock = anyio.run(hold_and_probe)

    assert own_lock == "held"
    assert other_lock == "free"


async def _probe_lock(path: Path) -> str:
    """Ask a real second OS process whether it can take this lock right now."""

    completed = await anyio.run_process(
        (sys.executable, "-c", _LOCK_PROBE, str(path)),
        env=subprocess_environment(),
        check=True,
    )
    return completed.stdout.decode("utf-8")


def test_a_cancelled_builder_releases_the_lock_a_second_builder_waits_on(
    tmp_path: Path,
) -> None:
    """A cancelled holder releases the flock then, not at garbage collection.

    The holder's own frames stay reachable through the cancellation it raises,
    which is what keeps a descriptor closed only by refcounting alive. A real
    second OS process is asked whether the lock is free, because that is the
    contender the cross-process lock exists for.
    """

    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    identity = _identity("a", "b")
    holding = anyio.Event()
    cancellations: list[BaseException] = []

    async def hold_until_cancelled() -> None:
        try:
            async with cache.build_lock(identity):
                holding.set()
                await anyio.sleep(30)
        except BaseException as cancellation:
            cancellations.append(cancellation)
            raise

    async def cancel_the_holder() -> str:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(hold_until_cancelled)
            await holding.wait()
            task_group.cancel_scope.cancel()
        lock_path = cache.root / f"{shared_task_environment_cache_key(identity)}.lock"
        return await _probe_lock(lock_path)

    after_cancellation = anyio.run(cancel_the_holder)

    assert cancellations
    assert after_cancellation == "free"


# A cache whose stall window is short enough to cross in a test. Only a caller
# whose own stall rule is under test gets one: a short window is also a promise
# that the machine schedules this process inside it, which a busy host breaks.
# Every other caller reads the same root through a cache with the default
# window, as a second process does.
_FAST_CACHE = {"stall_seconds": 0.4, "progress_interval_seconds": 0.05}
# How many stall windows a build that keeps moving runs for before it may finish.
_STALL_WINDOWS_OUTLASTED = 3
# Work changes this often, many times inside one progress interval, so every
# sample the builder's watcher takes sees a change however long the process was
# descheduled between two of them.
_WORK_TURN_SECONDS = 0.001
_WORK_STEPS = 24
_WORK_STEP_SECONDS = 0.05
_QUEUE_POLL_SECONDS = 0.01

_HOLDS_THE_LOCK = """
import fcntl
import sys
import time

handle = open(sys.argv[1], "ab")
fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
sys.stdout.write("held\\n")
sys.stdout.flush()
time.sleep(600)
"""


def _fast_cache(root: Path) -> SharedTaskEnvironmentCache:
    return SharedTaskEnvironmentCache(root, **_FAST_CACHE)


def _is_shared_locked(path: Path) -> bool:
    """Whether another descriptor holds `path` shared, as a queued waiter does."""

    try:
        handle = path.open("ab")
    except FileNotFoundError:
        return False
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


async def _wait_until_queued(
    cache: SharedTaskEnvironmentCache, identity: TaskEnvironmentSeedIdentity
) -> None:
    """Wait until a caller is blocked behind this identity's build lock."""

    queue = cache.root / f"{shared_task_environment_cache_key(identity)}.queue"
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not _is_shared_locked(queue):
            await anyio.sleep(_QUEUE_POLL_SECONDS)


async def _keep_moving_until_a_waiter_queues(
    cache: SharedTaskEnvironmentCache,
    identity: TaskEnvironmentSeedIdentity,
    work: Path,
) -> None:
    """Change `work` on every turn until the build is seen to have kept moving.

    It returns once three things are observed: the build has run for several of
    its stall windows, its watcher has beaten the progress file, and another
    caller is queued behind its lock. None of them is a schedule the machine
    has to keep, so a slow host only makes this take longer.
    """

    key = shared_task_environment_cache_key(identity)
    progress = cache.root / f"{key}.progress"
    queue = cache.root / f"{key}.queue"
    stamp_at_start = progress.read_bytes()
    outlasted = _STALL_WINDOWS_OUTLASTED * cache.stall_seconds
    started = anyio.current_time()
    with (
        anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        work.open("ab") as handle,
    ):
        while True:
            handle.write(b"x")
            handle.flush()
            await anyio.sleep(_WORK_TURN_SECONDS)
            if anyio.current_time() - started <= outlasted:
                continue
            if progress.read_bytes() == stamp_at_start:
                continue
            if _is_shared_locked(queue):
                return


def test_a_build_that_keeps_moving_outlasts_the_stall_window_and_its_waiter_reuses_it(
    tmp_path: Path,
) -> None:
    """A build is never cancelled for taking long, and a waiter waits it out.

    The build runs for several stall windows, so a clock over it would have
    cancelled the builder; it stays alive because its work keeps changing. The
    waiter, who arrived while the builder held the lock, finds the published
    entry and builds nothing.
    """

    builder_cache = _fast_cache(tmp_path / "cache")
    waiter_cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    identity = _identity("a", "b")
    builders: list[str] = []
    building = anyio.Event()

    def build_as(
        name: str, cache: SharedTaskEnvironmentCache
    ) -> Callable[[], Awaitable[Path]]:
        async def build() -> Path:
            if cache.entry(identity).exists():
                return cache.entry(identity)
            builders.append(name)
            staging = cache.open_staging(identity)
            staging.mkdir()
            building.set()
            await _keep_moving_until_a_waiter_queues(cache, identity, staging / "part")
            return cache.publish(staging, identity)

        return build

    async def scenario() -> tuple[Path, Path]:
        results: dict[str, Path] = {}

        async def run(name: str, cache: SharedTaskEnvironmentCache) -> None:
            results[name] = await shared_build(cache, identity, build_as(name, cache))

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(run, "builder", builder_cache)
            await building.wait()
            task_group.start_soon(run, "waiter", waiter_cache)
        return results["builder"], results["waiter"]

    builder_entry, waiter_entry = anyio.run(scenario)

    assert builders == ["builder"]
    assert builder_entry == waiter_entry == builder_cache.entry(identity)


class _LockstepWaiterClock:
    """The waiter's clock and poll pause, driven one observed poll at a time.

    The waiter measures the time between two heartbeats with ``monotonic`` and
    pauses between its looks with ``sleep``. Here ``monotonic`` only moves when
    the test moves it, and ``sleep`` parks the waiter until the test, having
    seen the poll, has beaten and resumed it. How long the host takes to
    schedule either side therefore changes nothing: the waiter looks once per
    heartbeat and the elapsed time is whatever the test says it is.
    """

    def __init__(self) -> None:
        self._now = 0.0
        self._polled = threading.Semaphore(0)
        self._resumed = threading.Semaphore(0)

    def monotonic(self) -> float:
        return self._now

    def sleep(self, _seconds: float) -> None:
        self._polled.release()
        if not self._resumed.acquire(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise AssertionError("the waiter was never resumed after its poll")

    def waiter_ended(self) -> None:
        """Wake a test that waits for a poll the waiter will never make."""

        self._polled.release()

    def await_poll(self) -> None:
        if not self._polled.acquire(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise AssertionError("the waiter never polled the holder")

    def resume(self, elapsed_seconds: float) -> None:
        self._now += elapsed_seconds
        self._resumed.release()


def test_a_waiter_keeps_waiting_behind_a_holder_that_keeps_beating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A beat restarts the waiter's window, so progress is never reported as hung.

    The waiter's rule compares the time between two beats with its window. The
    waiter's clock is held here, so the window is crossed by counted
    heartbeats, never by wall-clock time: after each observed poll the holder
    beats once and the clock moves half a window, until the waiter has been
    queued for several windows. A waiter that did not restart its window on a
    beat would report the holder as hung at the second poll.
    """

    cache = _fast_cache(tmp_path / "cache")
    identity = _identity("a", "b")
    clock = _LockstepWaiterClock()
    monkeypatch.setattr(cache_module, "time", clock)
    beat_step = cache.stall_seconds / 2
    beats_needed = int(_STALL_WINDOWS_OUTLASTED * cache.stall_seconds / beat_step) + 1

    async def scenario() -> tuple[int, bool]:
        acquired = anyio.Event()

        async def wait_behind_it() -> None:
            try:
                async with cache.build_lock(identity):
                    acquired.set()
            except BaseException:
                clock.waiter_ended()
                raise

        beats = 0
        async with anyio.create_task_group() as task_group:
            async with cache.build_lock(identity):
                task_group.start_soon(wait_behind_it)
                while beats < beats_needed:
                    await to_thread.run_sync(clock.await_poll)
                    cache.beat(identity)
                    beats += 1
                    if beats < beats_needed:
                        clock.resume(beat_step)
                still_waiting = not acquired.is_set()
            clock.resume(0.0)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await acquired.wait()
        return beats, still_waiting

    beats, still_waiting = anyio.run(scenario)

    assert still_waiting
    assert beats * beat_step > _STALL_WINDOWS_OUTLASTED * cache.stall_seconds


def test_a_build_that_stops_moving_is_cancelled_and_reported(tmp_path: Path) -> None:
    """A stalled builder releases the lock and raises the typed infrastructure fault."""

    cache = _fast_cache(tmp_path / "cache")
    identity = _identity("a", "b")

    async def stall() -> str:
        async def build() -> Path:
            cache.open_staging(identity).mkdir()
            await anyio.sleep(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            return cache.entry(identity)

        with pytest.raises(TaskEnvironmentUnavailable, match="no progress"):
            await shared_build(cache, identity, build)
        lock_path = cache.root / f"{shared_task_environment_cache_key(identity)}.lock"
        return await _probe_lock(lock_path)

    assert anyio.run(stall) == "free"


def test_a_build_its_stopping_host_cancels_goes_to_the_waiter(tmp_path: Path) -> None:
    """The stop leaves no entry and no failure: another Host's build succeeds."""

    identity = _identity("a", "b")
    caches = {name: _fast_cache(tmp_path / "cache") for name in ("stopped", "waiting")}

    async def race() -> Path:
        stop = ProviderStop()
        building = anyio.Event()
        published: list[Path] = []

        async def held() -> Path:
            caches["stopped"].open_staging(identity).mkdir()
            building.set()
            await anyio.sleep_forever()
            raise AssertionError("a cancelled build went on")

        async def complete() -> Path:
            # Under the lock the stopped build gave up, before this one publishes
            # into the directory both caches share.
            assert not caches["stopped"].entry(identity).exists()
            staging = caches["waiting"].open_staging(identity)
            staging.mkdir()
            return caches["waiting"].publish(staging, identity)

        async def stopped() -> None:
            with (
                bind_provider_stop(stop),
                pytest.raises(TaskEnvironmentUnavailable, match="Host stopped"),
            ):
                await shared_build(caches["stopped"], identity, held)

        async def waiting() -> None:
            published.append(await shared_build(caches["waiting"], identity, complete))

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as group:
                group.start_soon(stopped)
                await building.wait()
                group.start_soon(waiting)
                stop.set()
        return published[0]

    entry = anyio.run(race)
    assert [path.name for path in entry.parent.iterdir()] == [entry.name]


def test_a_waiter_behind_a_holder_that_shows_no_progress_reports_it_as_hung(
    tmp_path: Path,
) -> None:
    """A live holder that never moves is reported, and it keeps its lock."""

    cache = _fast_cache(tmp_path / "cache")
    identity = _identity("a", "b")
    holding = anyio.Event()
    release = anyio.Event()

    async def hold() -> None:
        async with cache.build_lock(identity):
            holding.set()
            await release.wait()

    async def wait_behind_it() -> str:
        await holding.wait()
        with pytest.raises(TaskEnvironmentUnavailable, match="no progress"):
            async with cache.build_lock(identity):
                pass
        lock_path = cache.root / f"{shared_task_environment_cache_key(identity)}.lock"
        return await _probe_lock(lock_path)

    async def scenario() -> str:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(hold)
            observed = await wait_behind_it()
            release.set()
        return observed

    assert anyio.run(scenario) == "held"


def test_a_waiter_takes_over_the_lock_of_a_builder_that_died(tmp_path: Path) -> None:
    """A SIGKILLed holder releases the flock, and the waiter sweeps what it left.

    The waiter's window is long here, so what ends its wait is the holder's
    death and not a stall report.
    """

    cache = SharedTaskEnvironmentCache(
        tmp_path / "cache", stall_seconds=60.0, progress_interval_seconds=0.05
    )
    identity = _identity("a", "b")
    lock_path = cache.root / f"{shared_task_environment_cache_key(identity)}.lock"

    async def scenario() -> Path:
        cache.root.mkdir(parents=True)
        abandoned = cache.open_staging(identity)
        abandoned.mkdir()
        (abandoned / "partial").write_text("half", encoding="utf-8")
        acquired = anyio.Event()
        swept: list[Path] = []

        async def wait_for_it() -> None:
            async with cache.build_lock(identity):
                swept.append(cache.open_staging(identity))
                acquired.set()

        async with await anyio.open_process(
            (sys.executable, "-c", _HOLDS_THE_LOCK, str(lock_path)),
            env=subprocess_environment(),
        ) as holder:
            assert holder.stdout is not None
            assert (await holder.stdout.receive()).decode().strip() == "held"
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(wait_for_it)
                await _wait_until_queued(cache, identity)
                assert not acquired.is_set()
                holder.kill()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await acquired.wait()
        assert not abandoned.exists()
        return swept[0]

    fresh = anyio.run(scenario)

    assert fresh.parent == cache.entry(identity).parent


def test_a_failed_build_is_reported_once_to_the_waiters_queued_behind_it(
    tmp_path: Path,
) -> None:
    """A waiter does not repeat a build that just failed, and a later caller builds.

    The builder shows no progress while it waits for its waiter to queue, so it
    runs under the default window: a short one would cancel it as stalled on a
    host that takes longer than the window to start the waiter.
    """

    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    identity = _identity("a", "b")
    failing = anyio.Event()
    release = anyio.Event()
    ran: list[str] = []

    async def fail_after_release() -> Path:
        failing.set()
        await release.wait()
        raise RuntimeError("uv failed to seed")

    async def attempt(name: str) -> Path:
        ran.append(name)
        return cache.entry(identity)

    async def scenario() -> tuple[str, str, Path]:
        outcomes: dict[str, str] = {}

        async def builder() -> None:
            try:
                await shared_build(cache, identity, fail_after_release)
            except TaskEnvironmentUnavailable as error:
                outcomes["builder"] = str(error)

        async def waiter() -> None:
            try:
                await shared_build(cache, identity, partial(attempt, "waiter"))
            except TaskEnvironmentUnavailable as error:
                outcomes["waiter"] = str(error)

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(builder)
            await failing.wait()
            task_group.start_soon(waiter)
            await _wait_until_queued(cache, identity)
            release.set()
        later = await shared_build(cache, identity, partial(attempt, "later"))
        return outcomes["builder"], outcomes["waiter"], later

    builder_reason, waiter_reason, later = anyio.run(scenario)

    assert ran == ["later"]
    assert later == cache.entry(identity)


def test_an_entry_becomes_visible_only_once_it_is_complete(tmp_path: Path) -> None:
    """Publication is a rename of a staging directory, never a build in place."""
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    identity = _identity("a", "b")

    async def build() -> tuple[bool, Path]:
        async with cache.build_lock(identity):
            staging = cache.open_staging(identity)
            staging.mkdir()
            (staging / "content").write_text("complete", encoding="utf-8")
            visible_mid_build = cache.entry(identity).exists()
            return visible_mid_build, cache.publish(staging, identity)

    visible_mid_build, entry = anyio.run(build)

    assert visible_mid_build is False
    assert (entry / "content").read_text(encoding="utf-8") == "complete"
    assert entry.parent.name == shared_task_environment_cache_key(identity)


def test_a_builder_that_died_leaves_nothing_a_later_builder_keeps(
    tmp_path: Path,
) -> None:
    """An abandoned staging directory is swept, and never mistaken for an entry."""
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    identity = _identity("a", "b")

    async def abandon_then_build() -> tuple[Path, Path]:
        async with cache.build_lock(identity):
            abandoned = cache.open_staging(identity)
            abandoned.mkdir()
            (abandoned / "partial").write_text("half", encoding="utf-8")
        async with cache.build_lock(identity):
            staging = cache.open_staging(identity)
            staging.mkdir()
            (staging / "content").write_text("complete", encoding="utf-8")
            return abandoned, cache.publish(staging, identity)

    abandoned, entry = anyio.run(abandon_then_build)

    assert not abandoned.exists()
    assert sorted(child.name for child in entry.parent.iterdir()) == [entry.name]


def _publish_marker(
    cache: SharedTaskEnvironmentCache,
    identity: TaskEnvironmentSeedIdentity,
    text: str,
) -> Path:
    async def build() -> Path:
        async with cache.build_lock(identity):
            staging = cache.open_staging(identity)
            staging.mkdir()
            (staging / "marker").write_text(text, encoding="utf-8")
            return cache.publish(staging, identity)

    return anyio.run(build)


def test_a_later_publication_keeps_the_original_path_and_bytes(tmp_path: Path) -> None:
    """A second build of one identity leaves the tree readers already import."""
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    identity = _identity("a", "b")
    entry = _publish_marker(cache, identity, "first")
    held = threading.Event()
    published = threading.Event()
    observed: dict[str, object] = {}

    def reader() -> None:
        stream = cache.acquire_reader(identity)
        try:
            held.set()
            assert published.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            fresh = (entry / "marker").read_text(encoding="utf-8")
            observed["fresh"] = fresh
            observed["path"] = cache.entry(identity)
        finally:
            cache.release_reader(stream)

    def writer() -> None:
        assert held.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        observed["published"] = _publish_marker(cache, identity, "second")
        published.set()

    threads = (
        threading.Thread(target=reader),
        threading.Thread(target=writer),
    )
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert not any(thread.is_alive() for thread in threads)
    assert observed["published"] == entry
    assert observed["path"] == entry
    assert observed["fresh"] == "first"
    assert (entry / "marker").read_text(encoding="utf-8") == "first"
    assert list(entry.parent.glob("environment.replaced-*")) == []
    assert list(entry.parent.glob("staging-*")) == []


def test_a_symlink_at_the_stable_path_is_not_retargeted(tmp_path: Path) -> None:
    """A planted symlink stays the stable path and the new staging is discarded."""
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    identity = _identity("a", "b")
    entry = cache.entry(identity)
    entry.parent.mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "marker").write_text("planted", encoding="utf-8")
    entry.symlink_to(target, target_is_directory=True)
    published = _publish_marker(cache, identity, "second")
    assert published == entry
    assert entry.is_symlink()
    assert (entry / "marker").read_text(encoding="utf-8") == "planted"
    assert list(entry.parent.glob("staging-*")) == []


def test_eviction_keeps_a_leased_entry_until_the_reader_releases_it(
    tmp_path: Path,
) -> None:
    """Eviction removes an unused entry and leaves a leased path readable."""
    cache = SharedTaskEnvironmentCache(
        tmp_path / "cache",
        bound=SealedRuntimeBound(keep=1, uv_cache_max_bytes=0),
    )
    current = _identity("a", "b")
    other = _identity("c", "d")
    current_entry = _publish_marker(cache, current, "current")
    other_entry = _publish_marker(cache, other, "other")
    os.utime(other_entry.parent, (1_000, 1_000))
    os.utime(current_entry.parent, (2_000, 2_000))
    stream = cache.acquire_reader(other)
    try:
        assert cache.evict_beyond_bound(current) == ()
        assert (other_entry / "marker").read_text(encoding="utf-8") == "other"
    finally:
        cache.release_reader(stream)
    lock = cache.root / f"{shared_task_environment_cache_key(other)}.lock"
    with lock.open("ab") as waiting_builder:
        assert cache.evict_beyond_bound(current) == (
            shared_task_environment_cache_key(other),
        )
        fcntl.flock(waiting_builder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with lock.open("ab") as new_builder, pytest.raises(BlockingIOError):
            fcntl.flock(new_builder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert not other_entry.exists()
    assert (current_entry / "marker").read_text(encoding="utf-8") == "current"


def test_an_unacceptable_occupied_path_is_left_unchanged(tmp_path: Path) -> None:
    """A tree the seed cannot accept stays at the stable path."""
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    entry = cache.entry(_SEED_IDENTITY)
    entry.mkdir(parents=True)
    (entry / "marker").write_text("stuck", encoding="utf-8")
    runtime = SealedRuntime(
        seed=_PublishingSeed(),
        runner=_ScriptedUv([]),
        shared_cache=cache,
    )
    with pytest.raises(TaskEnvironmentUnavailable) as caught:
        anyio.run(runtime.entry)
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert (entry / "marker").read_text(encoding="utf-8") == "stuck"
    assert not (entry / "bin").exists()


def test_a_task_write_stays_in_its_environment_and_out_of_the_published_entry(
    tmp_path: Path,
) -> None:
    """A sealed runtime stays exactly as it was published.

    The Context environment is a real, empty venv inside its own root. Writing
    a file there changes that directory and leaves the runtime alone.
    """

    runtime_root = context_runtime_root(tmp_path, ContextId("shared-cache-context"))
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")

    async def provision() -> tuple[frozenset[str], Path]:
        manager = _environment_manager(
            runtime_root, seed=_PublishingSeed(), shared_cache=cache
        )
        await manager.ensure(
            context_id=ContextId("shared-cache-context"), shared_dir=tmp_path / "shared"
        )
        return (
            _entry_contents(cache.entry(_SEED_IDENTITY)),
            runtime_environment_root(runtime_root),
        )

    before, venv = anyio.run(provision)
    (venv / "task-added.txt").write_text("this task\n", encoding="utf-8")

    assert venv.is_dir()
    assert not venv.is_symlink()
    assert venv.is_relative_to(runtime_root.resolve())
    assert _entry_contents(cache.entry(_SEED_IDENTITY)) == before
    assert not (cache.entry(_SEED_IDENTITY) / "task-added.txt").exists()


def _entry_contents(entry: Path) -> frozenset[str]:
    return frozenset(
        path.relative_to(entry).as_posix() for path in sorted(entry.rglob("*"))
    )


_SEED_IDENTITY = TaskEnvironmentSeedIdentity(perdura="a" * 64, perdura_abi="b" * 64)


class _PublishingSeed:
    """Write the one module a seeded environment must expose to validate."""

    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return _SEED_IDENTITY

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        del uv_cache
        _bootstrap_module(environment_root).parent.mkdir(parents=True, exist_ok=True)
        _bootstrap_module(environment_root).write_text("", encoding="utf-8")


class _PreparedOnlySeed:
    def __init__(self, identity: TaskEnvironmentSeedIdentity) -> None:
        self._identity = identity

    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return self._identity

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        raise AssertionError("Prepared-only access must not build a runtime")


@pytest.mark.asyncio
async def test_prepared_runtime_access_refuses_missing_or_changed_seed_without_building(
    tmp_path: Path,
) -> None:
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    runner = _ScriptedUv([])
    missing = SealedRuntime(
        seed=_PreparedOnlySeed(_SEED_IDENTITY), runner=runner, shared_cache=cache
    )
    with pytest.raises(RuntimeError):
        await missing.require_prepared_entry()
    prepared = await SealedRuntime(
        seed=_PublishingSeed(), runner=runner, shared_cache=cache
    ).entry()
    assert await missing.require_prepared_entry() == prepared
    changed = SealedRuntime(
        seed=_PreparedOnlySeed(_identity("c", "b")), runner=runner, shared_cache=cache
    )
    with pytest.raises(RuntimeError):
        await changed.require_prepared_entry()
    assert prepared.is_dir()


@pytest.mark.asyncio
async def test_python_source_is_selected_by_the_sealed_owner_not_a_task_selector(
    tmp_path: Path,
) -> None:
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    runner = _ScriptedUv([])
    runtime = SealedRuntime(seed=_PublishingSeed(), runner=runner, shared_cache=cache)
    entry = await runtime.entry()
    source = await runtime.require_python_runtime_source()
    task_python = tmp_path / "task" / ".venv" / "bin" / "python"
    task_python.parent.mkdir(parents=True)
    task_python.write_text("raise RuntimeError('Task entry must not be selected')")
    source.require_current()
    selected = await runtime.require_python_runtime_source()
    assert selected.launcher == entry / "bin" / "python"
    assert selected.launcher != task_python
    assert selected.site_packages.is_relative_to(entry)
    assert selected.seed_identity == (
        _SEED_IDENTITY.perdura,
        _SEED_IDENTITY.perdura_abi,
    )
    assert entry in selected.support_roots


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["launcher", "configuration", "manifest"])
async def test_python_source_retarget_is_refused_before_any_new_probe(
    tmp_path: Path, changed: str
) -> None:
    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    runner = _ScriptedUv([])
    runtime = SealedRuntime(seed=_PublishingSeed(), runner=runner, shared_cache=cache)
    entry = await runtime.entry()
    source = await runtime.require_python_runtime_source()
    before = tuple(runner.probes)
    # The runtime is sealed read-only; a privileged retarget starts by undoing that.
    for directory, _, names in os.walk(entry):
        os.chmod(directory, 0o700)
        for name in names:
            if not os.path.islink(os.path.join(directory, name)):
                os.chmod(os.path.join(directory, name), 0o600)
    if changed == "launcher":
        task_python = tmp_path / "task-python"
        task_python.write_text("raise RuntimeError('untrusted interpreter')")
        source.launcher.unlink()
        source.launcher.symlink_to(task_python)
    elif changed == "configuration":
        (entry / "pyvenv.cfg").write_text(f"home = {tmp_path}\n")
    else:
        (entry / "_perdura_seed.json").write_text("{}")
    with pytest.raises(RuntimeError):
        source.require_current()
    with pytest.raises(RuntimeError):
        await runtime.require_python_runtime_source()
    assert tuple(runner.probes) == before


def _bootstrap_module(environment_root: Path) -> Path:
    python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    return (
        environment_root
        / "lib"
        / python_version
        / "site-packages"
        / "perdura"
        / "infra"
        / "runtime"
        / "sandbox"
        / "bootstrap.py"
    )


class _PythonDownload:
    """How the scripted `uv venv` of a sealed runtime fetches its Python.

    `writes` is how many pieces it unpacks into uv's download staging, one per
    work turn; with `stalls` it then stops writing and never finishes, as a
    download whose connection hung does.
    """

    def __init__(self, *, writes: int, stalls: bool = False) -> None:
        self.writes = writes
        self.stalls = stalls

    async def fetch(self, install_dir: Path) -> None:
        staging = install_dir / ".temp" / "cpython-download" / "python" / "lib"
        staging.mkdir(parents=True, exist_ok=True)
        with (staging / "libpython.part").open("ab") as part:
            for _ in range(self.writes):
                part.write(b"x" * 64)
                part.flush()
                await anyio.sleep(_WORK_TURN_SECONDS)
        if self.stalls:
            await anyio.sleep_forever()
        (install_dir / "cpython-3.13").mkdir(exist_ok=True)


def _python_install_dir(env: dict[str, str] | None) -> Path:
    """The scripted uv's Python install directory, beside the build's uv cache."""

    return Path((env or {})["UV_CACHE_DIR"]).parent / "python"


class _ScriptedUv:
    """Answer the uv and import-probe commands one build and one install issue."""

    def __init__(
        self,
        install_targets: list[Path],
        *,
        download: _PythonDownload | None = None,
        probe_seconds: float = 0.0,
    ) -> None:
        self._install_targets = install_targets
        self._installed: set[Path] = set()
        self._download = download
        self._probe_seconds = probe_seconds
        self.probes: list[Path] = []

    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None,
        timeout: float | None,
    ) -> ProcessOutput:
        with anyio.fail_after(timeout):
            return await self._answer(command, env=env)

    async def _answer(
        self, command: tuple[str, ...], *, env: dict[str, str] | None
    ) -> ProcessOutput:
        python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        if command[1:3] == ("python", "dir"):
            return ProcessOutput(
                stdout=f"{_python_install_dir(env)}\n".encode(),
                stderr=b"",
                returncode=0,
            )
        if command[1:2] == ("venv",):
            if self._download is not None and not Path(command[3]).is_absolute():
                await self._download.fetch(_python_install_dir(env))
            environment = Path(command[-1])
            (environment / "lib" / python_version / "site-packages").mkdir(parents=True)
            (environment / "bin").mkdir()
            (environment / "bin" / "python").symlink_to(sys.executable)
            (environment / "pyvenv.cfg").write_text(
                f"home = {Path(sys.executable).resolve().parent}\n"
                f"version_info = {sys.version_info.major}.{sys.version_info.minor}\n",
                encoding="utf-8",
            )
            return ProcessOutput(stdout=b"", stderr=b"", returncode=0)
        if command[1:2] == ("-c",):
            await anyio.sleep(self._probe_seconds)
            self.probes.append(Path(command[0]))
            environment = Path(command[0]).absolute().parents[1]
            return ProcessOutput(
                stdout=f"{_bootstrap_module(environment)}\n".encode(),
                stderr=b"",
                returncode=0,
            )
        if command[1:3] == ("pip", "install"):
            target = Path(command[4]).resolve()
            self._install_targets.append(target)
            self._installed.add(target.parents[1])
            return ProcessOutput(stdout=b"", stderr=b"", returncode=0)
        if command[1:3] == ("pip", "freeze"):
            environment = Path(command[-1]).absolute().parents[1]
            if environment in self._installed:
                return ProcessOutput(
                    stdout=b"requests==2.32.0\n", stderr=b"", returncode=0
                )
        return ProcessOutput(stdout=b"", stderr=b"", returncode=0)


class _HeldSeed:
    """Hold the first build until the second Context starts preparing."""

    def __init__(self) -> None:
        self.builds = 0
        self.building = anyio.Event()
        self.waiter_started = anyio.Event()

    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return _SEED_IDENTITY

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        del uv_cache
        self.builds += 1
        self.building.set()
        await self.waiter_started.wait()
        _bootstrap_module(environment_root).parent.mkdir(parents=True, exist_ok=True)
        _bootstrap_module(environment_root).write_text("", encoding="utf-8")


class _SlowSeed:
    """A seed whose build takes a while, changing the tree as it goes."""

    def __init__(self) -> None:
        self.builds = 0

    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return _SEED_IDENTITY

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        del uv_cache
        self.builds += 1
        site_packages = _bootstrap_module(environment_root).parents[4]
        for step in range(_WORK_STEPS):
            (site_packages / f"part-{step}").write_text("x", encoding="utf-8")
            await anyio.sleep(_WORK_STEP_SECONDS)
        _bootstrap_module(environment_root).parent.mkdir(parents=True, exist_ok=True)
        _bootstrap_module(environment_root).write_text("", encoding="utf-8")


class _NothingToDiscard:
    def discard(self, tree: Path) -> None:
        raise AssertionError(f"a fresh environment discards nothing: {tree}")


def _environment_manager(
    runtime_root: Path,
    *,
    seed: TaskEnvironmentSeed,
    shared_cache: SharedTaskEnvironmentCache,
    runner: _ScriptedUv | None = None,
) -> TaskEnvironmentManager:
    runner = _ScriptedUv([]) if runner is None else runner
    return TaskEnvironmentManager(
        runtime_root,
        runtime=SealedRuntime(seed=seed, runner=runner, shared_cache=shared_cache),
        runner=runner,
        discard=_NothingToDiscard(),
    )


class _FailingSeed:
    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return _SEED_IDENTITY

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        del environment_root, uv_cache
        raise RuntimeError("uv failed to seed")


def test_two_managers_preparing_one_identity_build_it_once(tmp_path: Path) -> None:
    """Two Contexts starting together share one build and both receive its bytes."""

    builder_cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    waiter_cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    seed = _HeldSeed()

    def manager(name: str, cache: SharedTaskEnvironmentCache) -> TaskEnvironmentManager:
        return _environment_manager(
            tmp_path / name / "runtime", seed=seed, shared_cache=cache
        )

    async def prepare() -> None:
        async def ensure(name: str, cache: SharedTaskEnvironmentCache) -> None:
            if name == "second":
                seed.waiter_started.set()
            await manager(name, cache).ensure(
                context_id=ContextId(name), shared_dir=tmp_path / name / "shared"
            )

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(ensure, "first", builder_cache)
            await seed.building.wait()
            task_group.start_soon(ensure, "second", waiter_cache)

    anyio.run(prepare)

    assert seed.builds == 1
    entry = builder_cache.entry(_SEED_IDENTITY)
    assert _bootstrap_module(entry).is_file()
    for name in ("first", "second"):
        environment = (tmp_path / name / "runtime" / ".venv").resolve()
        assert (environment / "bin" / "python").is_file()


def test_a_build_that_fails_is_the_typed_infrastructure_fault(tmp_path: Path) -> None:
    """A failed seed reaches the caller as the fault the Job retries, not a bare error."""

    manager = _environment_manager(
        tmp_path / "task" / "runtime",
        seed=_FailingSeed(),
        shared_cache=_fast_cache(tmp_path / "cache"),
    )

    async def prepare() -> None:
        with pytest.raises(TaskEnvironmentUnavailable, match="uv failed to seed"):
            await manager.ensure(
                context_id=ContextId("task"), shared_dir=tmp_path / "task" / "shared"
            )

    anyio.run(prepare)


def test_a_python_download_that_keeps_moving_outlasts_the_stall_window(
    tmp_path: Path,
) -> None:
    """A slow first-job Python download completes: only its stopping bounds it.

    The scripted download writes into uv's install directory, outside the
    staging tree and uv cache, for several stall windows of the build, so a
    clock of that size, or a watcher blind to that directory, would cancel it.
    """

    cache = _fast_cache(tmp_path / "cache")
    turns = int(_STALL_WINDOWS_OUTLASTED * cache.stall_seconds / _WORK_TURN_SECONDS)
    manager = _environment_manager(
        tmp_path / "task" / "runtime",
        seed=_PublishingSeed(),
        shared_cache=cache,
        runner=_ScriptedUv([], download=_PythonDownload(writes=turns)),
    )

    async def prepare() -> None:
        await manager.ensure(
            context_id=ContextId("task"), shared_dir=tmp_path / "task" / "shared"
        )

    anyio.run(prepare)
    assert _bootstrap_module(cache.entry(_SEED_IDENTITY)).is_file()


def test_a_python_download_that_stops_is_cancelled_and_says_so(
    tmp_path: Path,
) -> None:
    cache = _fast_cache(tmp_path / "cache")
    manager = _environment_manager(
        tmp_path / "task" / "runtime",
        seed=_PublishingSeed(),
        shared_cache=cache,
        runner=_ScriptedUv([], download=_PythonDownload(writes=3, stalls=True)),
    )

    async def prepare() -> None:
        with pytest.raises(
            TaskEnvironmentUnavailable, match="made no progress"
        ) as stopped:
            await manager.ensure(
                context_id=ContextId("task"), shared_dir=tmp_path / "task" / "shared"
            )
        # A person reads what happens next and what to check.
        assert "was stopped. The next attempt builds it again." in str(stopped.value)
        assert "check the Host's free disk space" in str(stopped.value)

    anyio.run(prepare)
    assert not cache.entry(_SEED_IDENTITY).exists()


def test_a_build_command_past_its_clock_names_itself_and_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clock-bounded build step that expires leaves a reason, not an empty one."""

    started = anyio.Event()
    bounds = []

    class HeldProbe(_ScriptedUv):
        async def run(self, command, *, env, timeout):
            if command[1:2] == ("-c",):
                bounds.append(timeout)
                started.set()
            return await super().run(command, env=env, timeout=timeout)

    manager = _environment_manager(
        tmp_path / "task" / "runtime",
        seed=_PublishingSeed(),
        shared_cache=SharedTaskEnvironmentCache(tmp_path / "cache"),
        runner=HeldProbe([], probe_seconds=float("inf")),
    )

    async def prepare() -> TaskEnvironmentUnavailable:
        with pytest.raises(TaskEnvironmentUnavailable) as raised:
            await manager.ensure(
                context_id=ContextId("task"), shared_dir=tmp_path / "task" / "shared"
            )
        return raised.value

    async def with_clock():
        with held_loop_clock() as clock:
            async with anyio.create_task_group() as group:
                result = []

                async def run():
                    result.append(await prepare())

                group.start_soon(run)
                await started.wait()
                await anyio.lowlevel.checkpoint()
                clock.advance(3600)
            return result[0]

    failure = anyio.run(with_clock)
    assert isinstance(failure, TaskEnvironmentUnavailable)
    assert len(bounds) == 1 and bounds[0] > 0
    assert "-c" in str(failure)
    assert f"{bounds[0]:g}s" in str(failure)


def test_the_cache_root_follows_the_selected_instance_and_the_override_replaces_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root belongs to the instance asked about, until an override names another."""

    monkeypatch.delenv(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, raising=False)
    instance = tmp_path / "instance-a"

    assert shared_task_environment_cache(instance).root == (
        instance_task_environments_root(instance).resolve()
    )

    monkeypatch.setenv(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, str(tmp_path / "chosen"))

    assert (
        shared_task_environment_cache(instance).root == (tmp_path / "chosen").resolve()
    )


def _prepare_two_instances(
    tmp_path: Path, seed: _SlowSeed
) -> dict[str, TaskEnvironmentManager]:
    managers = {
        name: _environment_manager(
            tmp_path / name / "job" / "tasks" / "task" / "runtime",
            seed=seed,
            shared_cache=shared_task_environment_cache(tmp_path / name),
        )
        for name in ("instance-a", "instance-b")
    }

    async def prepare() -> None:
        async def ensure(name: str) -> None:
            await managers[name].ensure(
                context_id=ContextId("task"), shared_dir=tmp_path / name / "shared"
            )

        async with anyio.create_task_group() as task_group:
            for name in managers:
                task_group.start_soon(ensure, name)

    anyio.run(prepare)
    return managers


def test_instances_with_no_override_each_build_their_own_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, raising=False)
    seed = _SlowSeed()

    managers = _prepare_two_instances(tmp_path, seed)

    assert seed.builds == 2
    for name in managers:
        entry = shared_task_environment_cache(tmp_path / name).entry(_SEED_IDENTITY)
        assert entry.is_relative_to((tmp_path / name).resolve())
        assert _bootstrap_module(entry).is_file()


def test_two_instances_given_one_override_build_the_shared_entry_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contexts of two separate instance roots run on the one runtime that was built."""

    monkeypatch.setenv(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, str(tmp_path / "chosen"))
    seed = _SlowSeed()

    managers = _prepare_two_instances(tmp_path, seed)

    entry = shared_task_environment_cache(tmp_path / "instance-a").entry(_SEED_IDENTITY)
    assert seed.builds == 1
    assert _bootstrap_module(entry).is_file()
    for name in managers:
        environment = (
            tmp_path / name / "job" / "tasks" / "task" / "runtime" / ".venv"
        ).resolve()
        assert environment != entry
        assert (environment / "bin" / "python").is_file()
        assert not _bootstrap_module(environment).exists()


def test_the_progress_sample_sees_a_new_entry_but_does_not_walk_the_whole_uv_cache(
    tmp_path: Path,
) -> None:
    """A uv cache is sampled to a fixed depth, because a real one has millions of files."""

    cache = _fast_cache(tmp_path / "cache")
    identity = _identity("a", "b")
    bucket = cache.uv_cache / "archive-v0"
    (bucket / "wheel-a" / "deep" / "deeper").mkdir(parents=True)
    before = cache.progress_mark(identity)

    (bucket / "wheel-a" / "deep" / "deeper" / "late-file").write_text(
        "x", encoding="utf-8"
    )
    below_the_sample = cache.progress_mark(identity)
    (bucket / "wheel-b").mkdir()
    new_entry = cache.progress_mark(identity)

    assert below_the_sample == before
    assert new_entry != before


async def recorded_environment_failure(
    root: Path, stderr: bytes
) -> TaskEnvironmentUnavailable:
    """An injected command failure reported through environment provisioning."""

    class Runner(_ScriptedUv):
        async def run(self, command, *, env, timeout):
            if command[1:2] == ("venv",):
                return ProcessOutput(stdout=b"", stderr=stderr, returncode=1)
            return await super().run(command, env=env, timeout=timeout)

    runtime = SealedRuntime(
        seed=_PublishingSeed(),
        runner=Runner([]),
        shared_cache=SharedTaskEnvironmentCache(root / "cache"),
    )
    with pytest.raises(TaskEnvironmentUnavailable) as refused:
        await runtime.entry()
    return refused.value


@pytest.mark.skipif(os.geteuid() == 0, reason="permissions do not bind a superuser")
def test_a_sealed_runtime_cannot_be_changed_by_a_process_and_is_still_removable(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "environment"
    package = runtime / "lib" / "site-packages" / "greenlet"
    package.mkdir(parents=True)
    module = package / "__init__.py"
    module.write_text("VERSION = 1\n")
    cache_file = tmp_path / "uv-cache-file"
    cache_file.write_text("cached\n")
    linked = package / "linked.so"
    os.link(cache_file, linked)

    seal_read_only(runtime)
    seal_read_only(runtime)

    with pytest.raises(PermissionError):
        module.unlink()
    with pytest.raises(PermissionError):
        module.write_text("VERSION = 2\n")
    with pytest.raises(PermissionError):
        (package / "added.py").write_text("")
    with pytest.raises(PermissionError):
        (runtime / "lib" / "site-packages" / "extra").mkdir()
    assert module.read_text() == "VERSION = 1\n"
    # The link shared with the uv cache keeps its own mode.
    cache_file.write_text("still writable\n")

    remove_tree(runtime)

    assert not runtime.exists()
    assert cache_file.read_text() == "still writable\n"
