"""The Instance cache: one root for everything re-derivable, one reclaim rule.

A cache entry is anything rebuilt from canonical state plus an immutable
identity -- an extracted Plugin package, a process's scratch lease, and later
non-head namespace generations, boot artifacts and Context lifecycle caches.
Canonical state never lives under the cache root, so deleting the whole root
while no Host runs loses nothing and the next start rebuilds what it uses.

Layout: ``<root>/<area>/<key>/`` with ``<root>/<area>/<key>.lock`` beside it,
and ``<root>/<area>/staging-<key>-<uuid>/`` while an entry is being built.

The one reclaim rule: a process using an entry holds its lock shared for as
long as it uses it; an entry whose lock can be taken exclusively without
waiting is held by no live process and may be deleted at any time. ``flock``
(through portalocker, as the Instance lock uses it) is released by the kernel
however a holder dies, so no process identifier, age or timestamp takes part.
Every open of the cache reclaims every area.

A tree that leaves the Instance is discarded: one rename moves it into a fresh,
never-held key of the area `discarded`, so it is reclaimable from the moment it
lands there and the next open removes it if nothing else does first.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

import portalocker
from perdura.infra.runtime.instance_root_lease import InstanceRootLease
from perdura.infra.runtime.retained_directory import reconcile_retained_children
from perdura.primitive.durable_io import make_directories

_NAME = re.compile(r"[0-9a-z][0-9a-z_-]{0,127}")
_LOCK_SUFFIX = ".lock"
_STAGING_PREFIX = "staging-"
_STAGING_NAME = re.compile(r"staging-(?P<key>[0-9a-z][0-9a-z_-]{0,127})-[0-9a-f]{32}")
_ENTRY_NAME = re.compile(r"(?P<key>[0-9a-z][0-9a-z_-]{0,127})(?:\.lock)?")
# An exclusive holder only removes or rebuilds one entry, so a shared holder
# waits for milliseconds; the bound turns a wedged holder into an error.
SHARED_LOCK_WAIT_SECONDS = 30.0
DISCARDED_AREA = "discarded"
_LOCK_RETRY_SECONDS = 0.01

type EntryBuilder = Callable[[Path], None]
type EntryVerifier = Callable[[Path], bool]


class CacheEntryCorrupt(RuntimeError):
    """An entry another live process holds fails its verification."""

    def __init__(self, *, entry: Path, key: str) -> None:
        super().__init__(
            "location=CacheArea.hold "
            "cause=a cache entry another live process holds fails verification "
            f"context=entry={entry!s} key={key} "
            "expected=exactly the content its key names; stop the process that "
            "holds it so the next start can rebuild it"
        )
        self.entry = entry
        self.key = key


class CacheEntryLockTimeout(RuntimeError):
    """A shared hold waited longer than its bound for an exclusive holder."""

    def __init__(self, *, lock: Path, waited_seconds: float) -> None:
        super().__init__(
            "location=CacheArea.hold "
            "cause=a cache entry lock stayed exclusively held "
            f"context=lock={lock!s} waited_seconds={waited_seconds} "
            "expected=an exclusive holder releases within the bound"
        )
        self.lock = lock


@dataclass(slots=True)
class _KeyHold:
    """This process's one shared lock on a key and how many holders share it."""

    gate: threading.Lock = field(default_factory=threading.Lock)
    stream: BinaryIO | None = None
    holders: int = 0
    users: int = 0


class CacheArea:
    """One named area of the Instance cache; entries are addressed by key."""

    def __init__(
        self,
        root: Path,
        lifetime_holds: ExitStack,
        root_lease: InstanceRootLease | None = None,
    ) -> None:
        self._root = root
        self._lifetime_holds = lifetime_holds
        self._root_lease = root_lease
        self._held_for_lifetime: dict[str, Path] = {}
        self._guard = threading.Lock()
        self._lifetime_guard = threading.Lock()
        self._lifetime_gates: dict[str, threading.Lock] = {}
        self._keys: dict[str, _KeyHold] = {}

    @property
    def root(self) -> Path:
        return self._root

    def require_available(self) -> None:
        if self._root_lease is not None:
            self._root_lease.require()

    def entry(self, key: str) -> Path:
        """Return where the entry for `key` is, held or not."""

        return self._root / _require_name(key)

    @contextmanager
    def hold(
        self,
        key: str,
        *,
        build: EntryBuilder,
        verify: EntryVerifier,
    ) -> Iterator[Path]:
        """Yield the verified entry for `key`, held shared for the block.

        `build` writes the entry's content into the empty directory it is
        given; the entry becomes visible only by an atomic rename, so a reader
        never sees a partial one. An entry `verify` refuses is never yielded:
        it is rebuilt when no other process holds it, and otherwise
        `CacheEntryCorrupt` is raised.
        """

        self.require_available()
        entry = self.entry(key)
        with self._guard:
            held = self._keys.setdefault(key, _KeyHold())
            held.users += 1
        try:
            with held.gate:
                self._join(key, entry, held, build, verify)
            try:
                yield entry
            finally:
                with held.gate:
                    held.holders -= 1
                    if held.holders == 0 and held.stream is not None:
                        stream, held.stream = held.stream, None
                        _release(stream)
        finally:
            with self._guard:
                held.users -= 1
                if held.users == 0 and self._keys.get(key) is held:
                    del self._keys[key]

    def _join(
        self,
        key: str,
        entry: Path,
        held: _KeyHold,
        build: EntryBuilder,
        verify: EntryVerifier,
    ) -> None:
        """Count one more holder, taking the process's shared lock if first.

        One shared lock per key and process protects the entry from every
        other process however many holders share it, so descriptors do not
        grow with holders. Each holder still sees a verified entry; a bad one
        is repaired only while this process holds nothing else of the key.
        """

        if held.holders > 0:
            if not entry.exists():
                self._publish(key, entry, build)
            if not verify(entry):
                raise CacheEntryCorrupt(entry=entry, key=key)
            held.holders += 1
            return
        stream: BinaryIO | None = self._acquire_shared(key)
        try:
            if not entry.exists():
                self._publish(key, entry, build)
            if not verify(entry):
                _release(stream)
                stream = None
                stream = self._repair(key, entry, build, verify)
        except BaseException:
            if stream is not None:
                _release(stream)
            raise
        held.stream = stream
        held.holders = 1

    def hold_for_lifetime(
        self,
        key: str,
        *,
        build: EntryBuilder,
        verify: EntryVerifier,
    ) -> Path:
        """Return the verified entry for `key`, held until the cache closes.

        Callers of different keys build concurrently; callers of one key join
        the first, which owns that key's build.
        """
        self.require_available()
        with self._lifetime_guard:
            held = self._held_for_lifetime.get(key)
            if held is not None:
                return held
            gate = self._lifetime_gates.setdefault(key, threading.Lock())
        with gate:
            with self._lifetime_guard:
                held = self._held_for_lifetime.get(key)
                if held is not None:
                    return held
            manager = self.hold(key, build=build, verify=verify)
            entry = manager.__enter__()
            with self._lifetime_guard:
                self._lifetime_holds.push(manager.__exit__)
                self._held_for_lifetime[key] = entry
            return entry

    @contextmanager
    def hold_private(self) -> Iterator[Path]:
        """Yield a new empty entry only this block uses, removed when it exits."""

        key = uuid.uuid4().hex
        try:
            with self.hold(key, build=_empty, verify=Path.is_dir) as entry:
                yield entry
        finally:
            self.reclaim(only=frozenset({key}))

    def reclaim(
        self,
        *,
        keep: frozenset[str] = frozenset(),
        only: frozenset[str] | None = None,
    ) -> None:
        """Delete every entry no live process holds, except those in `keep`.

        A key in `keep` loses only its abandoned staging directories, so an
        opener does not rebuild the entries it is about to hold. `only`
        restricts the pass to those keys.
        """

        if self._root_lease is not None and not self._root_lease.available():
            return
        if not self._root.is_dir():
            return
        groups: dict[str, list[str]] = {}
        for child in self._root.iterdir():
            key = _key_of(child.name)
            if key is not None and (only is None or key in only):
                groups.setdefault(key, []).append(child.name)
        removable: set[str] = set()
        exclusive_locks: list[BinaryIO] = []
        try:
            for key, names in sorted(groups.items()):
                exclusive = _try_lock(self.lock_path(key), shared=False, create=True)
                if exclusive is None:
                    continue
                exclusive_locks.append(exclusive)
                if key in keep:
                    removable.update(
                        name for name in names if _STAGING_NAME.fullmatch(name)
                    )
                else:
                    removable.update(names)
                    removable.add(f"{key}{_LOCK_SUFFIX}")
            self._remove(removable)
        finally:
            for exclusive in exclusive_locks:
                _release(exclusive)

    def lock_path(self, key: str) -> Path:
        """The lock retained by every user of one existing entry."""

        return self._root / f"{_require_name(key)}{_LOCK_SUFFIX}"

    def _acquire_shared(self, key: str) -> BinaryIO:
        return _acquire_shared(
            self.lock_path(key), create=True, require_available=self.require_available
        )

    def _staging(self, key: str) -> Path:
        return self._root / f"{_STAGING_PREFIX}{key}-{uuid.uuid4().hex}"

    def _publish(self, key: str, entry: Path, build: EntryBuilder) -> None:
        staging = self._staging(key)
        build(staging)
        try:
            staging.rename(entry)
        except OSError:
            if not entry.is_dir():
                raise
            # Another process published the same key first; its entry is
            # verified like any other.
            self._remove({staging.name})

    def _repair(
        self,
        key: str,
        entry: Path,
        build: EntryBuilder,
        verify: EntryVerifier,
    ) -> BinaryIO:
        exclusive = _try_lock(self.lock_path(key), shared=False, create=True)
        if exclusive is None:
            raise CacheEntryCorrupt(entry=entry, key=key)
        try:
            if not verify(entry):
                if entry.exists() or entry.is_symlink():
                    aside = self._staging(key)
                    entry.rename(aside)
                    self._remove({aside.name})
                self._publish(key, entry, build)
        finally:
            _release(exclusive)
        shared = self._acquire_shared(key)
        if not verify(entry):
            _release(shared)
            raise CacheEntryCorrupt(entry=entry, key=key)
        return shared

    def _remove(self, names: set[str]) -> None:
        if not names:
            return
        retained = frozenset(
            child.name for child in self._root.iterdir() if child.name not in names
        )
        reconcile_retained_children(self._root, retained, keep_root_when_empty=True)


class InstanceCache:
    """The Instance's cache root; areas are named, entries keyed within them."""

    def __init__(
        self,
        root: Path,
        lifetime_holds: ExitStack,
        root_lease: InstanceRootLease | None = None,
    ) -> None:
        self._root = root
        self._lifetime_holds = lifetime_holds
        self._root_lease = root_lease
        self._areas: dict[str, CacheArea] = {}

    @classmethod
    @contextmanager
    def open(
        cls,
        root: Path,
        *,
        keep: Mapping[str, Iterable[str]] | None = None,
        root_lease: InstanceRootLease | None = None,
    ) -> Iterator[InstanceCache]:
        """Open the cache at `root`, reclaiming what no live process holds.

        Every existing area is reclaimed; `keep` names, per area, the keys the
        opener is about to hold. Holds taken for the cache's lifetime are
        released when the block exits; releasing removes nothing.
        """

        make_directories(root)
        kept = {
            _require_name(area): frozenset(_require_name(key) for key in keys)
            for area, keys in (keep or {}).items()
        }
        with ExitStack() as lifetime_holds:
            cache = cls(root.resolve(), lifetime_holds, root_lease)
            for child in sorted(cache._root.iterdir()):
                if child.is_dir() and _NAME.fullmatch(child.name):
                    cache.area(child.name).reclaim(
                        keep=kept.get(child.name, frozenset())
                    )
            yield cache

    @property
    def root(self) -> Path:
        return self._root

    def discard(self, tree: Path, *, instance_root: Path) -> str:
        """Move `tree` out of its path into the discarded area; return its key.

        The source path is free when this returns. The bytes stay until the
        area is next reclaimed. `tree` must be under `instance_root`, which
        holds the cache root, so the move is one rename on one filesystem; a
        cache entry is never discarded, because the cache's own rule reclaims
        it.
        """

        source = tree.parent.resolve() / tree.name
        owner = instance_root.resolve()
        if (
            not source.is_relative_to(owner)
            or not self._root.is_relative_to(owner)
            or source.is_relative_to(self._root)
        ):
            raise ValueError(
                "location=InstanceCache.discard "
                "cause=a discarded tree must lie under the Instance root and "
                f"outside the cache root context=tree={source!s} "
                f"instance_root={owner!s} cache_root={self._root!s}"
            )
        key = uuid.uuid4().hex
        try:
            source.rename(self.area(DISCARDED_AREA).entry(key))
        except FileNotFoundError:
            if source.exists() or source.is_symlink():
                raise
        return key

    def area(self, name: str) -> CacheArea:
        """Return the area `name`, creating its directory on first use."""

        if self._root_lease is not None:
            self._root_lease.require()
        area = self._areas.get(name)
        if area is None:
            root = self._root / _require_name(name)
            root.mkdir(exist_ok=True)
            area = CacheArea(root, self._lifetime_holds, self._root_lease)
            self._areas[name] = area
        return area


def _require_name(name: str) -> str:
    if not _NAME.fullmatch(name) or name.startswith(_STAGING_PREFIX):
        raise ValueError(
            "location=instance_cache cause=an area or key is not a cache name "
            f"context=name={name!r} expected=lowercase letters, digits, '_' or "
            "'-', at most 128 characters, starting with a letter or digit"
        )
    return name


def _key_of(name: str) -> str | None:
    for pattern in (_STAGING_NAME, _ENTRY_NAME):
        matched = pattern.fullmatch(name)
        if matched is not None:
            return matched.group("key")
    return None


def _empty(target: Path) -> None:
    target.mkdir()


@contextmanager
def hold_staging_directory(cache_root: Path, area: str, key: str) -> Iterator[Path]:
    """Yield a fresh staging path in `area` protected from concurrent reclaim.

    Holds `key`'s shared lease lock while the path is in use so a concurrent
    `InstanceCache.open` leaves it untouched; if the process is killed, the
    kernel releases the lock and the next `InstanceCache.open` reclaims the
    abandoned staging directory.
    """

    area_root = cache_root / _require_name(area)
    area_root.mkdir(parents=True, exist_ok=True)
    lock_path = area_root / f"{_require_name(key)}{_LOCK_SUFFIX}"
    stream = _acquire_shared(lock_path, create=True)
    try:
        yield area_root / f"{_STAGING_PREFIX}{key}-{uuid.uuid4().hex}"
    finally:
        _release(stream)


@contextmanager
def hold_existing_cache_entry(entry: Path, lock_path: Path) -> Iterator[Path]:
    """Retain a verified entry beyond the lifetime of its originating cache."""

    if lock_path != entry.with_name(f"{entry.name}{_LOCK_SUFFIX}"):
        raise ValueError("An existing cache entry requires its own lease lock")
    stream = _acquire_shared(lock_path, create=False)
    try:
        if not entry.is_dir():
            raise FileNotFoundError(f"The held cache entry is absent: {entry!s}")
        yield entry
    finally:
        _release(stream)


def _acquire_shared(
    lock_path: Path,
    *,
    create: bool,
    require_available: Callable[[], None] | None = None,
) -> BinaryIO:
    started = time.monotonic()
    while True:
        if require_available is not None:
            require_available()
        try:
            stream = _try_lock(lock_path, shared=True, create=create)
        except FileNotFoundError:
            if not create:
                raise
            # The cache area itself can have been discarded since it opened.
            # Recreate only the area, beneath the still-owned cache root.
            lock_path.parent.mkdir(exist_ok=True)
            stream = None
        if stream is not None:
            return stream
        waited = time.monotonic() - started
        if waited > SHARED_LOCK_WAIT_SECONDS:
            raise CacheEntryLockTimeout(lock=lock_path, waited_seconds=waited)
        time.sleep(_LOCK_RETRY_SECONDS)


def _try_lock(path: Path, *, shared: bool, create: bool) -> BinaryIO | None:
    """Take one non-blocking lock on the file that is at `path` now.

    A reclaimer removes a lock file while it holds it exclusively, so a stream
    opened before that removal can be locked after it; such a lock guards
    nothing, and the attempt is repeated against the file now at the path.
    Existing-entry consumers only read the publisher's lock file; they cannot
    create a replacement for an entry whose lease authority has disappeared.
    """

    flags = (
        portalocker.LockFlags.SHARED if shared else portalocker.LockFlags.EXCLUSIVE
    ) | portalocker.LockFlags.NON_BLOCKING
    stream = path.open("a+b" if create else "rb")
    try:
        portalocker.lock(stream, flags)
    except portalocker.LockException:
        stream.close()
        return None
    try:
        opened = os.fstat(stream.fileno())
        current = os.stat(path)
    except FileNotFoundError:
        _release(stream)
        return None
    except BaseException:
        _release(stream)
        raise
    if (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino):
        return stream
    _release(stream)
    return None


def _release(stream: BinaryIO) -> None:
    try:
        portalocker.unlock(stream)
    finally:
        stream.close()


__all__ = [
    "DISCARDED_AREA",
    "SHARED_LOCK_WAIT_SECONDS",
    "CacheArea",
    "CacheEntryCorrupt",
    "CacheEntryLockTimeout",
    "EntryBuilder",
    "EntryVerifier",
    "InstanceCache",
    "hold_existing_cache_entry",
    "hold_staging_directory",
]
