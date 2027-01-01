"""One built Task environment, keyed by seed identity and shared by many Tasks.

This is a separate module from ``task_environment.py`` because the two own
different lifetimes and serialize against different things. ``task_environment``
owns one Task's own environment generations: they live under that Task's
runtime root, they are removed with it, and concurrent mutation of one Task's
selector is excluded by an in-process ``anyio.Lock`` held by that runtime
root's one manager, which ``TaskEnvironmentRegistry`` is the sole holder of.
This module owns a build that outlives every Task referencing it,
lives on real disk outside any Task's runtime root, and must exclude *other
operating-system processes* -- twelve xdist workers reaching one unbuilt entry
at the same moment -- which an in-process lock cannot do. Keeping both in one
module would have made a reader deduce from position which lock protects which
state.

The publication rule is the one property every reader depends on: an entry is
built into a uniquely-named staging directory beside its final name and then
renamed into place, so a concurrent reader of the final name observes either
nothing or a complete, already-validated, already-manifest-written environment.
That rename happens only while the stable path is absent. A later build of the
same identity leaves the published tree in place and discards its own staging
directory, because a reader imports through the original path. A process that
has accepted an entry holds a shared lease until it is finished with that path.
Eviction removes an unused entry only while it holds the lease exclusively
across the removal, and it renames the tree off the stable path before deleting
it, so the path is never retargeted onto a different tree. A builder that dies
mid-build leaves an orphaned staging directory, never a half-written entry; the
next builder to hold the lock sweeps it.

A build is waited on by its progress, not by a deadline. The builder beats a
progress file whenever the work under its staging directory and uv cache moved,
and cancels its own build when it has not moved for ``stall_seconds``. That
window is the only bound on a build here: a build that keeps moving is never
cancelled for taking long. A waiter polls the lock. A holder that dies releases
the flock through the operating system and a waiter takes over; a holder that
is alive but has shown no progress for the window plus a grace is a hung one,
and the waiter reports it.

A Host that stops cancels its build and leaves no reason behind, so a waiter in
another Host takes the lock and builds, and so does the next start.
"""

from __future__ import annotations

import fcntl
import hashlib
import math
import os
import shutil
import stat
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import IO, TYPE_CHECKING

import anyio
import portalocker
from anyio import CancelScope, to_thread
from perdura.abi.plugin.provider_stream_liveness import wait_for_provider_stop
from perdura.infra.config.host_environment import (
    PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV,
)
from perdura.infra.persistence.instance.protected_storage import (
    protected_storage_directories,
    protected_storage_roots,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_task_environments_root,
)
from perdura.kernel.execution.sandbox_errors import TaskEnvironmentUnavailable
from perdura.primitive.durable_io import make_directories

if TYPE_CHECKING:  # pragma: no cover - typing only, and importing it would cycle
    from perdura.infra.runtime.execution.task_environment import (
        TaskEnvironmentSeedIdentity,
    )

# Salting the key keeps it from colliding with any other digest of the same two
# fingerprints, and versioning it lets a future change to what an entry contains
# claim a fresh key space instead of reading an old layout as current.
_CACHE_KEY_SALT = b"perdura-shared-task-environment-v1"
_CACHE_KEY_CHARS = 32
_ENTRY_NAME = "environment"

_WRITE_BITS = 0o222
_UV_CACHE_NAME = "uv"
WORKSPACE_WHEELS_NAME = "workspace-wheels"
_BUILD_INPUTS_LOCK_NAME = ".build-inputs.lock"
_STAGING_PREFIX = "staging-"
_LOCK_SUFFIX = ".lock"
_READER_SUFFIX = ".readers"
_QUEUE_SUFFIX = ".queue"
_PROGRESS_SUFFIX = ".progress"
_FAILED_SUFFIX = ".failed"
_LOCK_POLL_SECONDS = 0.05
# How long a build may go without any observable progress before its own
# builder cancels it. It is not a bound on how long a build may take.
BUILD_STALL_SECONDS = 180.0
BUILD_PROGRESS_INTERVAL_SECONDS = 5.0
# A waiter that has watched a live holder show no progress for this many
# observation intervals beyond the stall window reports the holder as hung, so
# a healthy holder always cancels itself first.
_WAITER_GRACE_INTERVALS = 2
# A uv cache is sampled this many directory levels deep: its buckets and the
# entries inside them, not every file of every cached wheel.
_UV_CACHE_SAMPLE_DEPTH = 2
# Where uv unpacks a Python it is still downloading, inside its install directory.
_UV_PYTHON_DOWNLOAD_STAGING = ".temp"

# Where an evicted entry is renamed before its tree is removed.
_EVICTED_PREFIX = ".evicted-"


@dataclass(frozen=True)
class SealedRuntimeBound:
    """How much an Instance-owned cache keeps: runtimes by count, build inputs by bytes."""

    keep: int
    uv_cache_max_bytes: int

    def __post_init__(self) -> None:
        if self.keep < 1 or self.uv_cache_max_bytes < 0:
            raise ValueError(
                "SealedRuntimeBound: keep must be at least 1 and "
                "uv_cache_max_bytes non-negative; "
                f"keep={self.keep} uv_cache_max_bytes={self.uv_cache_max_bytes}"
            )


# What a sample of a build's work looked like: entries, bytes, and the newest
# modification time under its staging directories and uv cache.
ProgressMark = tuple[int, int, int]


def shared_task_environment_cache_key(identity: TaskEnvironmentSeedIdentity) -> str:
    """Return the directory name one seed identity's shared entry occupies.

    The key is derived from exactly the value the existing manifest check
    already treats as the authority for "is this environment still correct", so
    two Tasks needing the identical build address the identical entry and a
    changed source fingerprint addresses a different one rather than
    overwriting it.
    """

    digest = hashlib.sha256()
    digest.update(_CACHE_KEY_SALT)
    digest.update(b"\0")
    digest.update(identity.perdura.encode("ascii"))
    digest.update(b"\0")
    digest.update(identity.perdura_abi.encode("ascii"))
    return digest.hexdigest()[:_CACHE_KEY_CHARS]


# What an environment looked like on disk when this Host proved it: the stat
# identity of its seed manifest and of its site-packages directory. Provisioning
# never edits a generation in place, so any change to what a proof covered
# shows up here as a different value.
EnvironmentFingerprint = tuple[int, ...]


def _tree_mark(root: Path, *, max_depth: int | None = None) -> ProgressMark:
    """Sample entries, bytes and the newest mtime under `root`, without following links.

    `max_depth` counts directory levels below `root` that are listed; `None` lists
    all of them. A uv cache holds millions of entries, so it is sampled to a fixed
    depth, where a download or an unpack still adds an entry.
    """

    entries = 0
    size = 0
    newest = 0
    pending = [(root, 1)]
    while pending:
        directory, depth = pending.pop()
        try:
            scanned = list(os.scandir(directory))
        except OSError:
            continue
        for entry in scanned:
            try:
                status = entry.stat(follow_symlinks=False)
                is_directory = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            entries += 1
            size += status.st_size
            newest = max(newest, status.st_mtime_ns)
            if is_directory and (max_depth is None or depth < max_depth):
                pending.append((Path(entry.path), depth + 1))
    return entries, size, newest


class SharedTaskEnvironmentCache:
    """Address, lock, and publish identity-keyed shared Task environments.

    Beside each entry's build lock live three small files, all owned here: the
    queue file waiters hold shared while they wait, the progress file the
    builder beats, and the failure record a builder leaves for the waiters that
    queued behind it.
    """

    def __init__(
        self,
        root: Path,
        *,
        stall_seconds: float = BUILD_STALL_SECONDS,
        progress_interval_seconds: float = BUILD_PROGRESS_INTERVAL_SECONDS,
        bound: SealedRuntimeBound | None = None,
    ) -> None:
        if stall_seconds <= 0 or progress_interval_seconds <= 0:
            raise ValueError(
                "SharedTaskEnvironmentCache: stall_seconds and "
                "progress_interval_seconds must be positive; "
                f"stall_seconds={stall_seconds} "
                f"progress_interval_seconds={progress_interval_seconds}"
            )
        self._root = root.resolve()
        self._stall_seconds = stall_seconds
        self._progress_interval_seconds = progress_interval_seconds
        self._bound = bound

    @property
    def bound(self) -> SealedRuntimeBound | None:
        """The eviction bound; None for a cache this Host does not own."""

        return self._bound

    def record_use(self, identity: TaskEnvironmentSeedIdentity) -> None:
        """Mark this identity's entry as the most recently used one."""

        try:
            os.utime(self._entry_root(identity))
        except FileNotFoundError:
            pass

    def evict_beyond_bound(
        self, current: TaskEnvironmentSeedIdentity
    ) -> tuple[str, ...]:
        """Remove the least recently used runtimes beyond the bound.

        The current identity is always kept. An entry whose build lock or reader
        lease is held is skipped. Each removed entry is renamed off its stable
        path and deleted there while the reader lease is held exclusively; a
        removal a crash interrupted is finished by the next call. Returns the
        evicted cache keys.
        """

        bound = self._bound
        if bound is None:
            return ()
        return self.evict_unprotected(
            frozenset({shared_task_environment_cache_key(current)}),
            keep_recent=bound.keep - 1,
        )

    def evict_unprotected(
        self, protected: frozenset[str], *, keep_recent: int
    ) -> tuple[str, ...]:
        """Evict unused entries beyond the caller's protected set and allowance."""
        if keep_recent < 0 or not all(_is_entry_key(key) for key in protected):
            raise ValueError("Invalid runtime cache retention inputs")
        if not self._root.is_dir():
            return ()
        for leftover in self._root.glob(f"{_EVICTED_PREFIX}*"):
            remove_tree(leftover)
        others = sorted(
            (
                child
                for child in self._root.iterdir()
                if _is_entry_key(child.name)
                and child.name not in protected
                and child.is_dir()
                and not child.is_symlink()
            ),
            key=lambda child: child.stat().st_mtime_ns,
            reverse=True,
        )
        evicted: list[str] = []
        for entry_root in others[keep_recent:]:
            if self._evict_entry(entry_root):
                evicted.append(entry_root.name)
        return tuple(evicted)

    def _evict_entry(self, entry_root: Path) -> bool:
        key = entry_root.name
        with (self._root / (key + _LOCK_SUFFIX)).open("ab") as build:
            try:
                fcntl.flock(build.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            reader = self._root / f"{key}{_READER_SUFFIX}"
            make_directories(self._root)
            stream = reader.open("a+b")
            try:
                portalocker.lock(
                    stream,
                    portalocker.LockFlags.EXCLUSIVE
                    | portalocker.LockFlags.NON_BLOCKING,
                )
            except portalocker.LockException:
                stream.close()
                return False
            try:
                trash = self._root / f"{_EVICTED_PREFIX}{uuid.uuid4().hex}"
                try:
                    entry_root.rename(trash)
                except OSError:
                    return False
                for suffix in (_QUEUE_SUFFIX, _PROGRESS_SUFFIX, _FAILED_SUFFIX):
                    (self._root / (key + suffix)).unlink(missing_ok=True)
                remove_tree(trash)
                # Keep the build lock path so an already-open waiter and a
                # new builder still contend on the same inode after eviction.
                return True
            finally:
                portalocker.unlock(stream)
                stream.close()

    @property
    def root(self) -> Path:
        return self._root

    @property
    def stall_seconds(self) -> float:
        return self._stall_seconds

    @property
    def progress_interval_seconds(self) -> float:
        return self._progress_interval_seconds

    @property
    def uv_cache(self) -> Path:
        """Return the uv cache the shared environment build uses.

        A Task Shell does not receive this cache or a private one. uv installs
        a cached wheel by cloning the files it unpacked, without
        re-hashing them, so whoever can write this cache decides the code of
        every later Task environment. It lives beside the entries rather than
        in the Host user's cache, which a macOS Task may write. An entry name is 32 hex
        characters, so this name never collides with one.
        """

        return self._root / _UV_CACHE_NAME

    def _acquire_build_inputs(self) -> IO[bytes]:
        make_directories(self._root)
        stream = (self._root / _BUILD_INPUTS_LOCK_NAME).open("a+b")
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
        except BaseException:
            stream.close()
            raise
        return stream

    @asynccontextmanager
    async def hold_build_inputs(self) -> AsyncIterator[None]:
        """Keep the uv cache and workspace wheels in place through installation."""
        lease = await to_thread.run_sync(self._acquire_build_inputs)
        try:
            yield
        finally:
            lease.close()

    def reclaim_build_inputs(self) -> int | None:
        """Retire over-budget inputs while no environment builder is using them."""
        bound = self._bound
        if bound is None or not self._root.is_dir():
            return None
        retired: list[Path] = []
        try:
            with (self._root / _BUILD_INPUTS_LOCK_NAME).open("a+b") as lease:
                try:
                    fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return None
                roots = tuple(
                    path
                    for path in (self.uv_cache, self._root / WORKSPACE_WHEELS_NAME)
                    if path.is_dir() and not path.is_symlink()
                )
                size = sum(_tree_mark(path)[1] for path in roots)
                if size <= bound.uv_cache_max_bytes:
                    return None
                for path in roots:
                    trash = self._root / f"{_EVICTED_PREFIX}{uuid.uuid4().hex}"
                    path.rename(trash)
                    retired.append(trash)
        finally:
            for trash in retired:
                remove_tree(trash)
        return size

    def entry(self, identity: TaskEnvironmentSeedIdentity) -> Path:
        """Return the final, published location one identity's environment has."""

        return self._entry_root(identity) / _ENTRY_NAME

    def reader_lock_path(self, identity: TaskEnvironmentSeedIdentity) -> Path:
        """The lease retained by every process that has accepted this entry."""

        return self._sibling(identity, _READER_SUFFIX)

    def acquire_reader(self, identity: TaskEnvironmentSeedIdentity) -> IO[bytes]:
        """Hold a shared lease until the caller releases it.

        Eviction takes this lease exclusively across removal of an unused
        entry. A held lease keeps the published tree at its stable path.
        Publication does not retarget that path.
        """

        path = self.reader_lock_path(identity)
        make_directories(self._root)
        stream = path.open("a+b")
        portalocker.lock(stream, portalocker.LockFlags.SHARED)
        return stream

    def release_reader(self, stream: IO[bytes]) -> None:
        """Drop one shared lease."""

        try:
            portalocker.unlock(stream)
        finally:
            stream.close()

    def _entry_root(self, identity: TaskEnvironmentSeedIdentity) -> Path:
        return self._root / shared_task_environment_cache_key(identity)

    def _sibling(self, identity: TaskEnvironmentSeedIdentity, suffix: str) -> Path:
        return self._root / (shared_task_environment_cache_key(identity) + suffix)

    def _lock_path(self, identity: TaskEnvironmentSeedIdentity) -> Path:
        return self._sibling(identity, _LOCK_SUFFIX)

    def progress_mark(
        self, identity: TaskEnvironmentSeedIdentity, *, downloads: Path | None = None
    ) -> ProgressMark:
        """Sample the work a build of this identity has produced so far.

        The mark covers this identity's staging directories, the uv cache the
        build installs from and, when given, uv's Python install directory, so a
        download, an unpack and an install each move it. uv unpacks a Python
        while it downloads it into that directory's `.temp`, which is sampled
        whole; the directory itself is sampled one level deep, where a finished
        install adds its entry. Another build moving the shared parts can only
        delay a stall report, never cause one.
        """

        trees = [
            _tree_mark(staging)
            for staging in self._entry_root(identity).glob(f"{_STAGING_PREFIX}*")
        ]
        trees.append(_tree_mark(self.uv_cache, max_depth=_UV_CACHE_SAMPLE_DEPTH))
        if downloads is not None:
            trees.append(_tree_mark(downloads, max_depth=1))
            trees.append(_tree_mark(downloads / _UV_PYTHON_DOWNLOAD_STAGING))
        return (
            sum(tree[0] for tree in trees),
            sum(tree[1] for tree in trees),
            max(tree[2] for tree in trees),
        )

    def beat(self, identity: TaskEnvironmentSeedIdentity) -> None:
        """Record that the build holding this identity's lock has made progress.

        The file's content, not its modification time, is what a waiter
        compares: a filesystem with coarse timestamps would show two beats in
        one tick as no beat at all.
        """

        path = self._sibling(identity, _PROGRESS_SUFFIX)
        path.write_bytes(uuid.uuid4().bytes)

    def _progress_stamp(self, identity: TaskEnvironmentSeedIdentity) -> bytes | None:
        try:
            return self._sibling(identity, _PROGRESS_SUFFIX).read_bytes()
        except OSError:
            return None

    def record_failure(
        self, identity: TaskEnvironmentSeedIdentity, reason: str
    ) -> None:
        """Leave the reason this build failed for the waiters queued behind it.

        Called by the holder before it releases the lock. With nobody queued
        there is no one to tell, so no record is left for a later caller to
        mistake for its own failure.
        """

        failed = self._sibling(identity, _FAILED_SUFFIX)
        with self._sibling(identity, _QUEUE_SUFFIX).open("ab") as queue:
            try:
                fcntl.flock(queue.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                failed.write_text(reason, encoding="utf-8")
                return
        failed.unlink(missing_ok=True)

    @asynccontextmanager
    async def build_lock(
        self,
        identity: TaskEnvironmentSeedIdentity,
    ) -> AsyncIterator[None]:
        """Hold this identity's cross-process build lock, and only this one.

        The lock is per identity rather than per cache root: two different
        identities never contend for one entry and have no reason to wait on
        each other. ``fcntl.flock`` is taken in a worker thread and released by
        closing the descriptor that holds it. The wait has no deadline of its
        own: it ends when the holder releases, dies, or is reported
        by `TaskEnvironmentUnavailable` as hung or as having failed.

        The close is shielded because releasing the lock is part of holding it:
        an unshielded ``await`` here re-raises at once under an enclosing
        cancel scope, leaving the descriptor to be closed whenever the
        cancellation that keeps these frames alive is finally collected, while
        a second builder of the same identity waits on a holder that is gone.
        """

        abandoned = threading.Event()
        try:
            handle = await to_thread.run_sync(
                partial(self._acquire, identity, abandoned),
                abandon_on_cancel=True,
            )
        except BaseException:
            abandoned.set()
            raise
        try:
            yield
        finally:
            with CancelScope(shield=True):
                await to_thread.run_sync(handle.close)

    def _acquire(
        self,
        identity: TaskEnvironmentSeedIdentity,
        abandoned: threading.Event,
    ) -> IO[bytes]:
        make_directories(self._root)
        build = self._lock_path(identity).open("ab")
        queue = self._sibling(identity, _QUEUE_SUFFIX).open("ab")
        waited = False
        try:
            waited = self._wait_for_lock(build, queue, identity, abandoned)
            queue.close()
            self._settle_failure_record(identity, waited=waited)
            self.beat(identity)
        except BaseException:
            queue.close()
            build.close()
            raise
        return build

    def _wait_for_lock(
        self,
        build: IO[bytes],
        queue: IO[bytes],
        identity: TaskEnvironmentSeedIdentity,
        abandoned: threading.Event,
    ) -> bool:
        """Poll the build lock, returning whether it was held when first asked."""

        build_fd = build.fileno()
        queue_fd = queue.fileno()
        waited = False
        stamp = self._progress_stamp(identity)
        changed_at = time.monotonic()
        window = self._stall_seconds + (
            _WAITER_GRACE_INTERVALS * self._progress_interval_seconds
        )
        while True:
            try:
                fcntl.flock(build_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                return waited
            if not waited:
                # Queue before the first look at the holder's progress, so a
                # failing holder finds this waiter when it decides who to tell.
                fcntl.flock(queue_fd, fcntl.LOCK_SH)
                waited = True
            if abandoned.is_set():
                raise InterruptedError("build lock wait abandoned by its caller")
            current = self._progress_stamp(identity)
            now = time.monotonic()
            if current != stamp:
                stamp = current
                changed_at = now
            elif now - changed_at >= window:
                raise TaskEnvironmentUnavailable(
                    "task_environment.shared_cache: the build holding this "
                    "identity's lock made no progress for "
                    f"{now - changed_at:.1f}s; "
                    f"cache_key={shared_task_environment_cache_key(identity)}"
                )
            time.sleep(_LOCK_POLL_SECONDS)

    def _settle_failure_record(
        self, identity: TaskEnvironmentSeedIdentity, *, waited: bool
    ) -> None:
        """Report a failure to the waiter it queued behind, or clear a stale one.

        A caller that took the lock without waiting is not behind any failure,
        so a record it finds is stale and it builds. A caller that waited
        reports it, and the last of the waiters queued behind it removes it.
        """

        failed = self._sibling(identity, _FAILED_SUFFIX)
        if not waited:
            failed.unlink(missing_ok=True)
            return
        try:
            reason = failed.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        with self._sibling(identity, _QUEUE_SUFFIX).open("ab") as queue:
            try:
                fcntl.flock(queue.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                failed.unlink(missing_ok=True)
        raise TaskEnvironmentUnavailable(reason)

    def open_staging(self, identity: TaskEnvironmentSeedIdentity) -> Path:
        """Return a fresh, unused staging name beside this identity's entry.

        Called under the build lock. Any staging directory still present here
        was abandoned by a builder that died before publishing, so it is swept
        now rather than accumulating: sweeping is safe precisely because a
        published entry never carries a staging name.
        """

        entry_root = self._entry_root(identity)
        make_directories(entry_root)
        for abandoned in (
            *entry_root.glob(f"{_STAGING_PREFIX}*"),
            *entry_root.glob(f"{_EVICTED_PREFIX}*"),
        ):
            if abandoned.is_dir() and not abandoned.is_symlink():
                remove_tree(abandoned)
        return entry_root / f"{_STAGING_PREFIX}{uuid.uuid4().hex}"

    def discard_entry(self, identity: TaskEnvironmentSeedIdentity) -> None:
        """Remove a published entry that no longer holds what it was built with.

        Called under the build lock, so the stable path is free for the rebuild
        that follows. The entry is renamed beside itself first, so a process
        that looks at the path meanwhile sees it absent rather than half
        removed; a process that already imported from it keeps what it opened.
        """

        entry = self.entry(identity)
        trash = entry.parent / f"{_EVICTED_PREFIX}{uuid.uuid4().hex}"
        try:
            entry.rename(trash)
        except FileNotFoundError:
            return
        remove_tree(trash)

    def publish(
        self,
        staging: Path,
        identity: TaskEnvironmentSeedIdentity,
    ) -> Path:
        """Install one complete staging directory at its stable entry path.

        Called under the build lock, on a staging directory whose environment
        is already seeded, validated, and manifest-written. The rename is the
        single observable transition from absent to complete; nothing is ever
        built at the final name. Once that path names an entry, including a
        symlink, a later build leaves it untouched and discards its own staging
        directory. Readers import through the original path, so publication
        never retargets it.
        """

        entry = self.entry(identity)
        if not entry.exists() and not entry.is_symlink():
            try:
                staging.rename(entry)
            except OSError:
                if entry.exists() or entry.is_symlink():
                    remove_tree(staging)
                    return entry
                raise
            return entry
        remove_tree(staging)
        return entry


async def shared_build[T](
    cache: SharedTaskEnvironmentCache,
    identity: TaskEnvironmentSeedIdentity,
    build: Callable[[], Awaitable[T]],
    *,
    downloads: Path | None = None,
) -> T:
    """Run `build` as this identity's one builder, bounded by its own progress.

    The lock wait has no deadline. While `build` runs, a watcher samples its
    work, including `downloads` when the build may download a Python there,
    every observation interval and beats the progress file when it moved;
    when it has not moved for the stall window the build is cancelled, which
    kills the uv under it, and the failure is recorded for the waiters queued
    behind it. Any other failure of `build` is recorded and reported the same
    way. Both leave the lock released. The stop of this Host ends the lock wait
    and the build alike, and is no failure to tell a waiter about.

    Raises:
        TaskEnvironmentUnavailable: the build failed or stalled, a build this
            call waited behind failed, or this Host stops.
    """

    outcome: list[T] = []
    failures: list[Exception] = []

    async def build_or_fail(scope: CancelScope) -> None:
        try:
            outcome.append(
                await _locked_build(cache, identity, build, downloads=downloads)
            )
        except Exception as error:
            failures.append(error)
        scope.cancel()

    async with anyio.create_task_group() as group:
        group.start_soon(build_or_fail, group.cancel_scope)
        await wait_for_provider_stop(math.inf)
        group.cancel_scope.cancel()
    if outcome:
        return outcome[0]
    if failures:
        raise failures[0]
    raise TaskEnvironmentUnavailable(
        "task_environment.shared_cache: the Host stopped before the shared task "
        "environment was built; "
        f"cache_key={shared_task_environment_cache_key(identity)}"
    )


async def _locked_build[T](
    cache: SharedTaskEnvironmentCache,
    identity: TaskEnvironmentSeedIdentity,
    build: Callable[[], Awaitable[T]],
    *,
    downloads: Path | None,
) -> T:
    async with cache.build_lock(identity):
        outcome: list[T] = []
        failures: list[Exception] = []

        async def run(scope: CancelScope) -> None:
            with scope:
                try:
                    outcome.append(await build())
                except Exception as error:
                    failures.append(error)

        async def watch(scope: CancelScope) -> None:
            sample = partial(cache.progress_mark, identity, downloads=downloads)
            mark = await to_thread.run_sync(sample)
            changed_at = anyio.current_time()
            while True:
                await anyio.sleep(cache.progress_interval_seconds)
                current = await to_thread.run_sync(sample)
                now = anyio.current_time()
                if current != mark:
                    mark = current
                    changed_at = now
                    await to_thread.run_sync(cache.beat, identity)
                elif now - changed_at >= cache.stall_seconds:
                    scope.cancel()
                    return

        build_scope = CancelScope()
        async with anyio.create_task_group() as group:
            group.start_soon(watch, build_scope)
            await run(build_scope)
            group.cancel_scope.cancel()
        if outcome:
            return outcome[0]
        key = shared_task_environment_cache_key(identity)
        if failures:
            error = failures[0]
            reason = (
                "task_environment.shared_cache: the shared task environment "
                f"build failed; cache_key={key} error_type={type(error).__name__} "
                f"reason={error}"
            )
        else:
            reason = (
                "The shared task environment build made no progress for "
                f"{cache.stall_seconds:g} s and was stopped. The next attempt "
                "builds it again. If this repeats, check the Host's free disk "
                "space and its connection to the package index. "
                f"cache_key={key}"
            )
        cache.record_failure(identity, reason)
        if failures:
            raise TaskEnvironmentUnavailable(reason) from failures[0]
        raise TaskEnvironmentUnavailable(reason)


def _is_entry_key(name: str) -> bool:
    return len(name) == _CACHE_KEY_CHARS and all(
        character in "0123456789abcdef" for character in name
    )


def shared_task_environment_cache(
    instance_root: Path, *, bound: SealedRuntimeBound | None = None
) -> SharedTaskEnvironmentCache:
    """Resolve the cache that holds the sealed runtimes of this instance.

    The cache belongs to its instance: a Host writes only inside the instance it
    was selected for, and each new instance builds once. Instances share a build
    only by asking to, through `PERDURA_TASK_ENVIRONMENT_CACHE_DIR`, as a test
    run whose many instance roots live under one temporary root does.
    """

    override = os.environ.get(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, "").strip()
    if override:
        # A cache shared on request may serve other Hosts' runtimes; no Host
        # evicts it.
        return SharedTaskEnvironmentCache(Path(override).expanduser())
    return SharedTaskEnvironmentCache(
        instance_task_environments_root(instance_root), bound=bound
    )


def protected_storage(instance_root: Path) -> Callable[[], tuple[Path, ...]]:
    """Bind the protected instance storage of this instance and its cache root.

    The cache root is resolved here, once, by the same `shared_task_environment_cache`
    every Task environment manager uses, and an override may place it outside
    this instance.
    """

    return partial(
        protected_storage_roots,
        instance_root,
        shared_task_environment_cache(instance_root).root,
    )


__all__ = [
    "BUILD_PROGRESS_INTERVAL_SECONDS",
    "BUILD_STALL_SECONDS",
    "SealedRuntimeBound",
    "SharedTaskEnvironmentCache",
    "protected_storage",
    "remove_tree",
    "seal_read_only",
    "shared_build",
    "shared_task_environment_cache",
    "shared_task_environment_cache_key",
]


def protected_directories(instance_root: Path) -> Callable[[], tuple[Path, ...]]:
    """Bind the directory projection of this Instance's protected storage."""
    return partial(
        protected_storage_directories,
        instance_root,
        shared_task_environment_cache(instance_root).root,
    )


def seal_read_only(root: Path) -> None:
    """Remove every write permission from a published runtime tree.

    A sealed runtime is shared by every Context of its identity, and a Task
    process must not change it in any sandbox mode, including full-access and a
    host without an OS sandbox, where no mount makes it read-only. Without write
    permission on its directories a package manager an Agent runs cannot
    uninstall, replace or add anything in it. A file another path also links to
    (a uv cache hardlink) keeps its mode so the shared inode is not changed. A
    symbolic link is never followed. The root directory is sealed last, so a
    root without write permission marks a tree that was sealed completely and a
    sealing a crash interrupted is finished by the next call. The permission
    does not bind a superuser.
    """

    if root.is_symlink() or not root.is_dir() or not root.stat().st_mode & _WRITE_BITS:
        return
    for directory, _, names in os.walk(root, topdown=False):
        for name in names:
            path = os.path.join(directory, name)
            information = os.lstat(path)
            if stat.S_ISREG(information.st_mode) and information.st_nlink == 1:
                os.chmod(path, stat.S_IMODE(information.st_mode) & ~_WRITE_BITS)
        mode = stat.S_IMODE(os.lstat(directory).st_mode)
        if directory != str(root):
            os.chmod(directory, mode & ~_WRITE_BITS)
    os.chmod(root, stat.S_IMODE(root.lstat().st_mode) & ~_WRITE_BITS)


def remove_tree(path: Path) -> None:
    """Delete one tree, making a sealed one writable first; a missing path is fine."""

    if path.is_symlink() or not path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return
    for directory, _, _ in os.walk(path):
        try:
            os.chmod(directory, stat.S_IMODE(os.lstat(directory).st_mode) | 0o700)
        except OSError:
            continue
    shutil.rmtree(path, ignore_errors=True)
