"""Event-driven external source bindings owned by active Context lifecycles."""

from __future__ import annotations

import errno
import os
import resource
import select
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from fnmatch import fnmatch
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Final, Protocol
from uuid import uuid4

import anyio
from anyio.abc import TaskGroup, TaskStatus
from anyio.lowlevel import checkpoint
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.data_plane import (
    DataPlaneContentRoot,
    DataPlanePathsSource,
)
from perdura.abi.plugin.data_plane_binding import (
    OwnedDataPlaneSurfaceBinding,
)
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    RUNTIME_INSTRUCTION_WATCH_ID_PREFIX,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    FilesystemWatchSource,
    MsgActionSpec,
    RecordExternalEventFire,
    RegisterEventSubscription,
    SubscriptionId,
    WebhookEventSource,
)
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.app.source_supervision import (
    state_source_failure,
)
from perdura.infra.runtime.file_watch_authority import (
    AuthorizedFileWatchSource,
    FileWatchAuthority,
    FileWatchEntry,
    FileWatchListing,
    FileWatchPage,
)
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.messages import EVENT_SUBSCRIPTION_REGISTERED
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.source_failure import (
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.webhooks import (
    ATTACH_WEBHOOK_EVENT_TARGET,
    DETACH_WEBHOOK_EVENT_TARGET,
    AttachWebhookEventTarget,
    DetachWebhookEventTarget,
    InstanceWebhookState,
    WebhookEventTarget,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import MessageLogPage
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
)
from watchfiles import Change, DefaultFilter
from watchfiles._rust_notify import WatchfilesRustInternalError


class EventSourceBindingRuntimePort(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def current(self, context_id: ContextId) -> ContextState: ...

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots: ...

    def command_time(self) -> OccurredAt: ...

    def new_deadline(self) -> LocalDeadline: ...

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...

    @property
    def webhook_state(self) -> InstanceWebhookState: ...

    async def submit_instance(
        self,
        command: Command,
    ) -> object: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> object: ...


# `watchfiles` reports three kinds. A rename inside a watched root arrives as
# a deletion of the old name and a creation of the new one.
_CHANGE_KINDS: Final[Mapping[Change, FileChangeKind]] = {
    Change.added: FileChangeKind.CREATED,
    Change.modified: FileChangeKind.MODIFIED,
    Change.deleted: FileChangeKind.DELETED,
}


# A Run's declared resident content is watched by default: an Agent whose
# instructions change while it works is told, rather than silently reading
# different instructions at its next Step. These are Context Events, listed
# beside Agent Events and stated as the runtime's by their origin, so an Agent
# cannot cancel one. They are registered once per Context root; only a live
# execution holds the corresponding file watcher.
_DEFAULT_INSTRUCTION_MESSAGE: Final = (
    "Resident content you were given has changed on disk. The next Step reads "
    "it again; nothing else is required of you."
)


def default_watch_id(
    root: DataPlaneContentRoot, source: FilesystemWatchSource
) -> SubscriptionId:
    """Reuse one resident-content subscription for the same canonical source."""
    identity = derive_intent_digest(
        "resident-content-source", root.value, source.model_dump_json()
    )
    return SubscriptionId(
        f"{RUNTIME_INSTRUCTION_WATCH_ID_PREFIX}{root.value}:{identity}"
    )


def _declared_watch_paths(
    declarations: tuple[OwnedDataPlaneSurfaceBinding, ...],
) -> Mapping[DataPlaneContentRoot, tuple[str, ...]]:
    """Group every declared resident path by the root it resolves against.

    Derived from the declarations themselves rather than from a filename this
    module knows, so a path the host or a Plugin adds is watched without an
    edit here and cannot drift from what is read into a Step.
    """

    by_root: dict[DataPlaneContentRoot, set[str]] = {}
    for owned in declarations:
        source = owned.declaration.source
        if not isinstance(source, DataPlanePathsSource):
            continue
        for declared in source.paths:
            by_root.setdefault(declared.root, set()).add(declared.relative_path)
    return {root: tuple(sorted(paths)) for root, paths in sorted(by_root.items())}


@dataclass(frozen=True)
class _Absent:
    """A declared path with nothing at it."""


@dataclass(frozen=True)
class _Present:
    """What a declared path's own entry looked like when it was last read."""

    size: int
    mtime_ns: int


type _Observation = _Absent | _Present


def _observe(source: AuthorizedFileWatchSource, relative: str) -> _Observation:
    """Read one declared path's own entry, without descending into it."""

    observed = source.observe(relative)
    if observed is None:
        return _Absent()
    return _Present(size=observed.size, mtime_ns=observed.mtime_ns)


def _change_between(
    previous: _Observation, current: _Observation
) -> FileChangeKind | None:
    """The change kind a declared watch reports, or `None` when there is none."""

    if previous == current or isinstance(current, _Absent):
        return None
    if isinstance(previous, _Absent):
        return FileChangeKind.CREATED
    return FileChangeKind.MODIFIED


def _names_a_declared_entry(relative: str, declared: str) -> bool:
    """Whether a change at `relative` can alter `declared`'s own entry.

    The entry is its own metadata: it changes when the path itself, an
    ancestor that holds it, or (for a directory) one of its direct entries
    changes. The root itself is an ancestor of every path.
    """

    return (
        relative in ("", declared)
        or declared.startswith(f"{relative}/")
        or relative.rpartition("/")[0] == declared
    )


# What one comparison of one directory may read. Listing and reading 1,000
# entries measured 2.4 ms on the machine this was decided on, 10,000 measured
# 20 ms and 100,000 measured 757 ms, and a comparison runs on the Context's own
# observer at every advance. A directory holding more than this is not
# compared: its patterns are matched against notifications, as every pattern
# was before patterns were compared at all.
COMPARED_DIRECTORY_ENTRY_LIMIT: Final = 1000

# How far before a subscription's registration an entry's modification time
# may lie and still count as written after it. The registration time is read
# from the Host's clock and an entry's time is stamped by the kernel from its
# tick clock, which trails by up to one tick: 10 ms at the coarsest tick rate
# Linux ships. Two ticks of slack make the error an extra fire for an entry
# written in the 20 ms before the registration, never a missing one.
_REGISTRATION_SLACK_NS: Final = 20_000_000

# How many entries the notification census authorizes under one acquisition
# before it yields the event loop. Each entry is decided by the full file
# policy, which measured about 1 ms on the machine this was decided on, so a
# page keeps the loop's longest turn in the tens of milliseconds however large
# a directory is; a directory is never read under one acquisition with another.
_CENSUS_PAGE: Final = 32

# How often the census starts a directory's listing again because the directory
# was replaced between two of its pages, before it reads that directory as
# unreadable this time. A replacement is a change, so a notification follows.
_CENSUS_RESTARTS: Final = 3

# How many directories or entries the kernel notifications acquire under one
# acquisition before they yield the event loop. Each is acquired by the full
# file policy, which measured a few milliseconds on the machine this was decided
# on, so the up to 512 a Host holds are acquired a page at a time.
_KERNEL_PAGE: Final = 8

_WILDCARDS: Final = frozenset("*?[")

# How many directory levels below a pattern's literal prefix a kernel
# notification follows. A directory deeper than this has none of its own.
KERNEL_SUBDIRECTORY_DEPTH: Final = 4

# How long a created or modified file's own entry, its size and modification
# time, must read the same before the file fires. A writer the Host does not
# control can take seconds to write a large file and need not rename it into
# place, so only the reader can tell a file still being written from one that
# is done: a file fires once it has stopped changing for this long, a file
# renamed into place complete included, and a file that never stops growing,
# such as a log, never fires.
FILE_SETTLE_SECONDS: Final = 2.0
# The most files one Context's binding holds waiting to settle. A change beyond
# it fires when it is seen, as every change did before files were settled,
# rather than being lost.
SETTLING_FILE_LIMIT: Final = 4096


def _has_wildcard(component: str) -> bool:
    return any(character in _WILDCARDS for character in component)


@dataclass(frozen=True)
class _ComparedDirectory:
    """One directory whose own entries a subscription's patterns name.

    `directory` is relative to the source's root, in POSIX form, and empty for
    the root itself. `names` are the last components of the patterns that
    name its entries.
    """

    directory: str
    names: tuple[str, ...]
    patterns: tuple[str, ...]

    @property
    def listed(self) -> bool:
        """Whether reading it takes a listing rather than one read per name."""

        return any(_has_wildcard(name) for name in self.names)

    def names_entry(self, name: str) -> bool:
        return any(fnmatch(name, pattern) for pattern in self.names)


def _compared_directories(source: FileEventSource) -> tuple[_ComparedDirectory, ...]:
    """The directories whose entries this source's patterns name.

    A pattern is compared when every directory component of it is literal and
    only its last component may hold a wildcard: `report.csv`, `inbox/*.txt`.
    Any other pattern -- a wildcard directory component, or `**` anywhere --
    names entries no single listing holds, and is absent from the result.
    """

    by_directory: dict[str, list[tuple[str, str]]] = {}
    for pattern in source.paths:
        components = pattern.split("/")
        if any(component in {"", "."} for component in components):
            continue
        if any(_has_wildcard(component) for component in components[:-1]):
            continue
        if "**" in components[-1]:
            continue
        by_directory.setdefault("/".join(components[:-1]), []).append(
            (components[-1], pattern)
        )
    return tuple(
        _ComparedDirectory(
            directory=directory,
            names=tuple(name for name, _ in named),
            patterns=tuple(pattern for _, pattern in named),
        )
        for directory, named in sorted(by_directory.items())
    )


def _literal_prefixes(source: FileEventSource) -> frozenset[str]:
    """The directories below which this source's patterns may match.

    One per pattern that holds a wildcard: the leading components that are
    literal, in POSIX form and empty for the root itself. `fnmatch` lets a
    wildcard cross `/`, so such a pattern can match anywhere below its prefix.
    A pattern with no wildcard names one path and has no prefix.
    """

    prefixes: set[str] = set()
    for pattern in source.paths:
        components = pattern.split("/")
        if any(component in {"", "."} for component in components):
            continue
        if not any(_has_wildcard(component) for component in components):
            continue
        literal: list[str] = []
        for component in components:
            if _has_wildcard(component):
                break
            literal.append(component)
        prefixes.add("/".join(literal))
    return frozenset(prefixes)


def _kernel_subdirectories(
    prefixes: frozenset[str], known: frozenset[str]
) -> tuple[str, ...]:
    """The directories a wildcard subscription asks the kernel to watch.

    Every literal prefix, whether or not a census has read it, and each
    directory the last census read below one, at most `KERNEL_SUBDIRECTORY_DEPTH`
    levels down. Nearest first, so a spent budget leaves the deepest unwatched.
    """

    wanted: dict[str, int] = {}
    for prefix in prefixes:
        base = len(prefix.split("/")) if prefix else 0
        wanted.setdefault(prefix, 0)
        for relative in known:
            if relative == prefix:
                continue
            if prefix and not relative.startswith(f"{prefix}/"):
                continue
            depth = len(relative.split("/")) - base
            if depth <= KERNEL_SUBDIRECTORY_DEPTH:
                wanted[relative] = min(wanted.get(relative, depth), depth)
    return tuple(sorted(wanted, key=lambda relative: (wanted[relative], relative)))


@dataclass(frozen=True)
class _OverLimit:
    """A directory holding more entries than one comparison may read."""


type _DirectoryObservation = Mapping[str, _Present] | _OverLimit


def _observe_directory(
    source: AuthorizedFileWatchSource, compared: _ComparedDirectory
) -> _DirectoryObservation:
    """Read the entries one compared directory's patterns name, without descending."""

    if not compared.listed:
        return {
            name: observation
            for name in compared.names
            if isinstance(
                observation := _observe(
                    source,
                    f"{compared.directory}/{name}" if compared.directory else name,
                ),
                _Present,
            )
        }
    entries: dict[str, _Present] = {}
    try:
        listing = source.list_directory(
            compared.directory, limit=COMPARED_DIRECTORY_ENTRY_LIMIT + 1
        )
    except (FileNotFoundError, NotADirectoryError):
        return entries
    if len(listing) > COMPARED_DIRECTORY_ENTRY_LIMIT:
        return _OverLimit()
    for entry in listing:
        if compared.names_entry(entry.name):
            entries[entry.name] = _Present(size=entry.size, mtime_ns=entry.mtime_ns)
    return entries


@dataclass(frozen=True)
class _AgentTarget:
    """One active file subscription an Agent registered, and what it compares."""

    record: EventSubscriptionRecord
    key: _RootKey
    directories: tuple[_ComparedDirectory, ...]
    changes: frozenset[FileChangeKind]


@dataclass(frozen=True)
class _DeclaredTarget:
    """One live Run's active default watch over one declared root."""

    record: EventSubscriptionRecord
    key: _RootKey
    paths: tuple[str, ...]
    changes: frozenset[FileChangeKind]


# kqueue exists only on macOS and the BSDs. On Linux, the watcher's own inotify
# watches do not lose an event without saying so, so the binding holds
# no kernel notification there.
_KERNEL_NOTIFICATIONS: Final = hasattr(select, "kqueue")
# The most entry notifications one Host holds across all its Contexts, and the
# share of the soft open-file limit they may take: a macOS process started from
# launchd gets 256 descriptors, which this leaves 224 of for everything else.
ENTRY_NOTIFICATION_LIMIT: Final = 512
_ENTRY_NOTIFICATION_SHARE: Final = 8


def entry_notification_budget() -> int:
    """How many entry notifications this Host may hold, from its open-file limit."""

    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY:
        return ENTRY_NOTIFICATION_LIMIT
    return min(ENTRY_NOTIFICATION_LIMIT, soft // _ENTRY_NOTIFICATION_SHARE)


class _EntryBudget:
    """The entry notifications every Context's binding draws from."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.held = 0

    def take(self) -> bool:
        if self.held >= self.limit:
            return False
        self.held += 1
        return True

    def give_back(self) -> None:
        self.held -= 1


if sys.platform != "linux" and sys.platform != "win32":
    # A directory: an entry created, moved in or out, or removed writes it. An
    # entry: a rewrite in place writes or extends it, a touch changes its
    # attributes. Either going away or moving means its descriptor no longer
    # names the path.
    _GONE: Final = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
    _DIRECTORY_CHANGES: Final = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | _GONE
    _ENTRY_CHANGES: Final = _DIRECTORY_CHANGES | select.KQ_NOTE_ATTRIB

    class _KernelWatches:
        """Kernel notifications for what the comparison reads.

        macOS FSEvents can lose a file event under load without saying so, and a
        directory the person named changes while its Context is parked, so its
        notification may be the only thing that would run the comparison. A
        kqueue vnode watch comes from the kernel rather than `fseventsd`: one on
        each compared directory reports entries appearing, moving and going, and
        one on each entry the comparison holds reports that entry rewritten in
        place, which changes no directory entry. A notification only says that
        something changed; the comparison decides what fires.
        """

        def __init__(self, budget: _EntryBudget) -> None:
            self._queue = select.kqueue()
            self._budget = budget
            self._directories: dict[Path, int] = {}
            self._subdirectories: dict[Path, int] = {}
            self._entries: dict[Path, int] = {}
            self._refused: set[Path] = set()
            self._capped = False

        def fileno(self) -> int:
            return self._queue.fileno()

        @property
        def entry_capacity(self) -> int:
            return max(
                0,
                self._budget.limit
                - self._budget.held
                + len(self._entries)
                + len(self._subdirectories),
            )

        def watch(
            self,
            directories: Mapping[Path, int],
            subdirectories: Mapping[Path, int],
            entries: Mapping[Path, int],
            context_id: ContextId,
        ) -> tuple[bool, frozenset[Path]]:
            """Hold exactly these paths; what a path not held before is now held.

            Returns whether any path was newly held, and the subdirectories
            that were. A subdirectory or entry beyond the Host's budget is not
            held: its directory still reports it appearing, moving and going.
            """

            for held, wanted, budgeted in (
                (self._directories, directories, False),
                (self._subdirectories, subdirectories, True),
                (self._entries, entries, True),
            ):
                for path in tuple(held):
                    replacement = wanted.get(path)
                    retained = os.fstat(held[path])
                    current = os.fstat(replacement) if replacement is not None else None
                    if current is None or (retained.st_dev, retained.st_ino) != (
                        current.st_dev,
                        current.st_ino,
                    ):
                        os.close(held.pop(path))
                        if budgeted:
                            self._budget.give_back()
            self._refused &= directories.keys() | subdirectories.keys() | entries.keys()
            opened = False
            opened_subdirectories: set[Path] = set()
            for path in sorted(directories.keys() - self._directories.keys()):
                descriptor = self._open(
                    path, directories[path], _DIRECTORY_CHANGES, context_id
                )
                if descriptor is not None:
                    self._directories[path] = descriptor
                    opened = True
            for held, wanted, changes in (
                (self._subdirectories, subdirectories, _DIRECTORY_CHANGES),
                (self._entries, entries, _ENTRY_CHANGES),
            ):
                for path in sorted(wanted.keys() - held.keys()):
                    if not self._budget.take():
                        if not self._capped:
                            self._capped = True
                            logger.warning(
                                "[event_source_binding] kernel notification budget "
                                "spent; further directories and entries report "
                                "only what their parents' notifications and file "
                                "notifications report | context_id={} limit={}",
                                context_id,
                                self._budget.limit,
                            )
                        break
                    descriptor = self._open(path, wanted[path], changes, context_id)
                    if descriptor is None:
                        self._budget.give_back()
                        continue
                    held[path] = descriptor
                    opened = True
                    if held is self._subdirectories:
                        opened_subdirectories.add(path)
            return opened, frozenset(opened_subdirectories)

        def _open(
            self, path: Path, source_fd: int, changes: int, context_id: ContextId
        ) -> int | None:
            if path in self._refused:
                return None
            try:
                descriptor = os.dup(source_fd)
            except OSError as error:
                self._refused.add(path)
                logger.warning(
                    "[event_source_binding] kernel notification unavailable; the "
                    "path follows file notifications | context_id={} path={} "
                    "errno={}",
                    context_id,
                    str(path),
                    error.errno,
                )
                return None
            try:
                self._queue.control(
                    [
                        select.kevent(
                            descriptor,
                            filter=select.KQ_FILTER_VNODE,
                            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            fflags=changes,
                        )
                    ],
                    0,
                    0,
                )
            except BaseException:
                os.close(descriptor)
                raise
            return descriptor

        def drain(self) -> frozenset[Path]:
            """Take the pending notifications, dropping a path that went away.

            Returns the directories that reported a change. A dropped path is
            opened again by the next comparison that finds it.
            """

            held = (
                len(self._directories) + len(self._subdirectories) + len(self._entries)
            )
            events = self._queue.control(None, max(held, 1), 0)
            ready = {event.ident for event in events}
            gone = {event.ident for event in events if event.fflags & _GONE}
            changed = {
                path
                for held_directories in (self._directories, self._subdirectories)
                for path, descriptor in held_directories.items()
                if descriptor in ready
            }
            for path, descriptor in tuple(self._directories.items()):
                if descriptor in gone:
                    os.close(self._directories.pop(path))
            for path, descriptor in tuple(self._subdirectories.items()):
                if descriptor in gone:
                    os.close(self._subdirectories.pop(path))
                    self._budget.give_back()
            for path, descriptor in tuple(self._entries.items()):
                if descriptor in gone:
                    os.close(self._entries.pop(path))
                    self._budget.give_back()
            return frozenset(changed)

        def close(self) -> None:
            for descriptor in self._directories.values():
                os.close(descriptor)
            for descriptor in self._subdirectories.values():
                os.close(descriptor)
                self._budget.give_back()
            for descriptor in self._entries.values():
                os.close(descriptor)
                self._budget.give_back()
            self._directories.clear()
            self._subdirectories.clear()
            self._entries.clear()
            self._queue.close()

else:

    class _KernelWatches:
        """Absent where the platform has no kqueue; never constructed there."""

        def __init__(self, budget: _EntryBudget) -> None:
            raise RuntimeError("kernel notifications need kqueue")

        def fileno(self) -> int:
            raise NotImplementedError

        @property
        def entry_capacity(self) -> int:
            raise NotImplementedError

        def watch(
            self,
            directories: Mapping[Path, int],
            subdirectories: Mapping[Path, int],
            entries: Mapping[Path, int],
            context_id: ContextId,
        ) -> tuple[bool, frozenset[Path]]:
            raise NotImplementedError

        def drain(self) -> frozenset[Path]:
            raise NotImplementedError

        def close(self) -> None:
            raise NotImplementedError


class DataPlaneDeclarationsPort(Protocol):
    """The registered resident-content declarations, read at reconcile time."""

    async def __call__(
        self, run: RunRecord
    ) -> tuple[OwnedDataPlaneSurfaceBinding, ...]: ...


@dataclass
class _Settling:
    """A created or modified file waiting for its entry to stop changing.

    `reading` is its entry as last read, `None` before the first read, and
    `since` the binding clock's time at which that reading was first seen.
    """

    record: EventSubscriptionRecord
    relative: str
    change: FileChangeKind
    source_token: str | None
    reading: _Present | None
    since: float


@dataclass
class _CensusFrame:
    """The running watcher's census state, shared with the kernel trigger.

    A kernel notification for a directory below a wildcard pattern runs the same
    census a hint runs, so the census, its last result and the notifier it arms
    belong to one frame guarded by the binding's census lock. `closed` is set
    under that lock before the notifier is released.
    """

    roots: tuple[NativeNotificationRoot, ...]
    notifier: NativeNotifications
    watch_filter: DefaultFilter
    previous: dict[tuple[str, str], _Present]
    closed: bool = False


@dataclass(frozen=True)
class _CensusScope:
    """What a census reads again when it need not read the whole tree.

    By source token and relative path: `listings` are directories whose own
    entries are read again, `subtrees` paths whose whole tree is. A census
    also lists every directory it finds that the last census did not list.
    Everything else keeps the last census's reading.
    """

    listings: frozenset[tuple[str, str]] = frozenset()
    subtrees: frozenset[tuple[str, str]] = frozenset()


def _parent(relative: str) -> str:
    return relative.rpartition("/")[0]


def _hint_scope(hints: Iterable[NativeNotificationHint]) -> _CensusScope | None:
    """What a batch of hints asks the census to read; `None` for everything.

    A hint names an entry whose parent's listing changed: that listing is read
    again. An entry created, removed, moved or unnamed in its change can be a
    whole tree that arrived or left, so its tree is read again; one modified
    is not, so only its own listing is, should it be a directory. A hint
    without a source or a name, or for a root itself, reads the whole tree, as
    does a name that does not stay below its root.
    """

    listings: set[tuple[str, str]] = set()
    subtrees: set[tuple[str, str]] = set()
    for hint in hints:
        token, relative = hint.source_token, hint.relative
        if token is None or not relative:
            return None
        parts = PurePosixPath(relative).parts
        if (
            PurePosixPath(relative).is_absolute()
            or "/".join(parts) != relative
            or ".." in parts
            or "." in parts
        ):
            return None
        listings.add((token, _parent(relative)))
        if hint.change is Change.modified:
            listings.add((token, relative))
        else:
            subtrees.add((token, relative))
    return _CensusScope(frozenset(listings), frozenset(subtrees))


def _census_location(path: Path) -> tuple[str, str]:
    """A kernel-notified census path as its source token and relative path."""

    token, *parts = path.parts
    return token, "/".join(parts)


@dataclass
class _TreeReading:
    """What one subscription's census read of its tree.

    `directories` maps each directory the census listed to the paths of the
    entries it held; `readings` holds every entry read, by source token and
    relative path. Kept for the next census of the same watcher, which reads
    again only what its scope names, while the same held source decides with
    the same inputs.
    """

    token: str
    decision_inputs: object
    readings: dict[tuple[str, str], _Present]
    directories: dict[str, set[str]]

    def copy(self) -> _TreeReading:
        return _TreeReading(
            self.token,
            self.decision_inputs,
            dict(self.readings),
            {directory: set(names) for directory, names in self.directories.items()},
        )

    def forget(self, relative: str) -> None:
        """Forget everything read below `relative`, and that it was listed."""

        pending = [relative]
        while pending:
            listed = self.directories.pop(pending.pop(), None)
            if listed is None:
                continue
            for child in listed:
                self.readings.pop((self.token, child), None)
                pending.append(child)

    def relist(self, directory: str, entries: Iterable[FileWatchEntry]) -> list[str]:
        """Take a directory's fresh listing; the directories to list next.

        Those are the directories it holds that are not listed yet, and those
        whose own entry changed, which a change to their listing does.
        """

        previous = self.directories.get(directory, set())
        listed: set[str] = set()
        unlisted: list[str] = []
        for entry in entries:
            child = f"{directory}/{entry.name}" if directory else entry.name
            listed.add(child)
            reading = _Present(entry.size, entry.mtime_ns)
            before = self.readings.get((self.token, child))
            self.readings[(self.token, child)] = reading
            if entry.is_directory and not entry.is_symlink:
                if child not in self.directories or before != reading:
                    unlisted.append(child)
            else:
                self.forget(child)
        for child in previous - listed:
            self.readings.pop((self.token, child), None)
            self.forget(child)
        self.directories[directory] = listed
        return unlisted

    def plan(self, scope: _CensusScope) -> tuple[set[str], set[str]] | None:
        """The listings and subtrees this tree reads again for `scope`.

        Each named path is read from the nearest directory the last census
        listed: a path below a directory it did not list is read as the tree
        of that directory's nearest unlisted ancestor. `None` when the root
        itself was not listed, so the whole tree is read.
        """

        if "" not in self.directories:
            return None
        listings: set[str] = set()
        subtrees: set[str] = set()

        def anchor(relative: str) -> None:
            child, parent = relative, _parent(relative)
            while parent not in self.directories:
                child, parent = parent, _parent(parent)
            listings.add(parent)
            subtrees.add(child)

        for token, relative in scope.listings:
            if token != self.token:
                continue
            if relative in self.directories:
                listings.add(relative)
            else:
                anchor(relative)
        for token, relative in scope.subtrees:
            if token == self.token:
                anchor(relative)
        nested = {
            subtree
            for subtree in subtrees
            if any(ancestor in subtrees for ancestor in _ancestors(subtree))
        }
        subtrees -= nested
        listings = {
            listing
            for listing in listings
            if listing not in subtrees
            and not any(ancestor in subtrees for ancestor in _ancestors(listing))
        }
        return listings, subtrees


def _ancestors(relative: str) -> Iterable[str]:
    """Every proper ancestor of a nonempty relative path, the root excluded."""

    parent = _parent(relative)
    while parent:
        yield parent
        parent = _parent(parent)


@dataclass
class _CensusTree:
    """What the last census of one watcher read, by subscription."""

    notifier: NativeNotifications
    subscriptions: dict[SubscriptionId, _TreeReading]


@dataclass(frozen=True)
class _FileNotification:
    source_token: str
    relative: str
    change: FileChangeKind


# What a Context log advance must differ in for a filesystem change to have
# had a moment to originate, or for what is watched to differ: each live Run's
# identity, phase and last transition (a Run starting, a Step exiting after
# Agent code ran, a Run settling), the active subscriptions (a registration or
# withdrawal), and the current file policy of the Context and its ancestors
# (any grant, rule or goal epoch). `None` for a Context with nothing to watch.
type _FilesystemMoment = tuple[
    tuple[object, ...], frozenset[SubscriptionId], CurrentFilePolicy | None
]


# The facts a file source's root depends on: which root it names, whose Run it
# resolves for, and the directory it names instead of a root. None changes for a
# subscription's lifetime, so a root resolved once for this key is the root for
# every later advance.
_RootKey = tuple[DataPlaneContentRoot, RunId | None, str | None]


def _root_key(record: EventSubscriptionRecord) -> _RootKey | None:
    """The root key of an active file subscription, or `None` for any other."""

    source = record.subscription.source
    if record.status.value != "active" or not isinstance(source, FileEventSource):
        return None
    return (source.root, record.subscription.registered_by_run_id, source.directory)


class _Binding:
    def __init__(
        self,
        *,
        context_id: ContextId,
        runtime: EventSourceBindingRuntimePort,
        declarations: DataPlaneDeclarationsPort,
        entry_budget: _EntryBudget,
        file_sources: FileWatchAuthority,
        settle_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        self.context_id = context_id
        self.runtime = runtime
        self.declarations = declarations
        self._entry_budget = entry_budget
        self._file_sources = file_sources
        self._settle_seconds = settle_seconds
        self._clock = clock
        # The created or modified files waiting to settle, by subscription and
        # path, in the order they were first seen; `_follow_settling` sleeps
        # until the earliest is due, and wakes on this event when none was.
        self._settling: dict[tuple[SubscriptionId, str], _Settling] = {}
        self._settling_wakeup = anyio.Event()
        self._settling_capped = False
        self._comparison_lock = anyio.Lock()
        # Serializes every census and owns the running watcher's frame, so a
        # hint and a kernel notification never take two censuses at once.
        self._census_lock = anyio.Lock()
        self._census_frame: _CensusFrame | None = None
        # The directories each Agent subscription's last census read, relative
        # to its root, and the kernel-watched paths whose readiness runs one.
        self._census_directories: dict[SubscriptionId, frozenset[str]] = {}
        self._census_paths: frozenset[Path] = frozenset()
        # Whether a subdirectory was newly armed, or a wildcard subscription
        # has no census reading yet, so a census is owed after the comparison,
        # and the directories that census reads: `None` for the whole tree.
        self._census_owed = False
        self._census_owed_listings: set[tuple[str, str]] | None = set()
        # What the running watcher's last census read, for the next to start
        # from.
        self._census_tree: _CensusTree | None = None
        self._census_asked: set[SubscriptionId] = set()
        # The reading of each notification-matched file at the moment it fired,
        # so a hint that arrives late for a version already fired, from FSEvents
        # after the kernel's notification or the reverse, fires nothing.
        self._fired_readings: dict[tuple[str, str], _Present] = {}
        self._subdirectory_cache: dict[
            SubscriptionId,
            tuple[frozenset[str], frozenset[str], tuple[str, ...]],
        ] = {}
        self._source_subscription_ids: frozenset[SubscriptionId] = frozenset()
        self._runtime_source_runs: dict[SubscriptionId, frozenset[RunId]] = {}
        self._cancel_scope: anyio.CancelScope | None = None
        self._task_group: TaskGroup | None = None
        self._roots: frozenset[NativeNotificationRoot] = frozenset()
        self._stop_watch: anyio.Event | None = None
        self._watch_stopped: anyio.Event | None = None
        self._closed = anyio.Event()
        self._closing = False
        self._degraded = False
        # Consecutive watch failures, and the open unavailability episode the
        # Context was told about, if any.
        self._watch_failures = 0
        self._unavailable_episode: str | None = None
        # The kernel notifications over compared directories and their
        # entries, while `run` holds them; `None` on a platform without kqueue.
        self._kernel: _KernelWatches | None = None
        # Resolved roots of keys whose directory existed when first asked.
        self._resolved_roots: dict[SubscriptionId, NativeNotificationRoot] = {}
        # The subscription records the key set below was derived from, compared
        # by identity: frozen state is replaced, never edited, on a change.
        self._indexed_state: (
            tuple[
                tuple[RunRecord, ...],
                tuple[EventSubscriptionRecord, ...],
                tuple[_DeclaredTarget, ...],
            ]
            | None
        ) = None
        self._active_keys: frozenset[_RootKey] = frozenset()
        # The Run and subscription records, and the declared paths, the last
        # default-subscription pass saw; an advance that changed none of them
        # has no Run left to give a default watch.
        # The last observation of each (default subscription, declared path)
        # the comparison made. A slot it has not read yet is absent from the
        # map, and its first observation is not a change.
        self._observed: dict[tuple[SubscriptionId, _RootKey, str], _Observation] = {}
        # The live Runs' active default watches, with the Run records,
        # subscription records and declared paths they were derived from.
        self._declared_targets: tuple[_DeclaredTarget, ...] = ()
        self._declared_targets_seen: (
            tuple[
                tuple[RunRecord, ...],
                tuple[EventSubscriptionRecord, ...],
                Mapping[RunId, Mapping[DataPlaneContentRoot, tuple[str, ...]]],
                Mapping[RunId, Mapping[DataPlaneContentRoot, FilesystemWatchSource]],
            ]
            | None
        ) = None
        # The active file subscriptions Agents registered, by id, with the
        # subscription records they were derived from. Run identity is
        # provenance: an Agent subscription remains active after its Run ends.
        self._agent_targets: Mapping[SubscriptionId, _AgentTarget] = {}
        self._agent_targets_seen: tuple[EventSubscriptionRecord, ...] | None = None
        # Every subscription id the previous derivation held, or `None` before
        # the first: one that is there when the binding first looks may have been
        # owed a fire while no binding was looking, if it has not fired yet.
        self._known_subscriptions: frozenset[SubscriptionId] | None = None
        # Subscriptions whose first reading is judged against their registration,
        # by the Message that registered them, until that Message's time is read.
        self._awaiting_registration: dict[SubscriptionId, MessageId] = {}
        self._registered_ns: dict[SubscriptionId, int] = {}
        self._registrations_read: LogPosition = LogPosition(0)
        # Registration times read for Messages whose subscription this binding
        # has not yet looked at, by Message.
        self._registration_times: dict[MessageId, int] = {}
        # Subscriptions whose first census reading was judged against their
        # registration, and the census entries written since a registration
        # that no notification has reported yet, with their change. While a
        # watcher installs, a subscription's judgement is its latest census,
        # taken when it ends.
        self._census_judged: set[SubscriptionId] = set()
        self._census_owed_entries: dict[tuple[str, str], Change] = {}
        self._installing = False
        self._install_owed: dict[SubscriptionId, dict[tuple[str, str], Change]] = {}
        # A replaced watcher's last census, by each subscription it judged: the
        # replacement's first census owes what differs from it.
        self._census_baselines: dict[
            SubscriptionId, Mapping[tuple[str, str], _Present]
        ] = {}
        # The last observation of each (subscription, compared directory). A
        # slot not read yet is absent, and how its first observation is taken
        # depends on whether the subscription's registration time was read.
        self._directories_observed: dict[
            tuple[SubscriptionId, str], _DirectoryObservation
        ] = {}
        # The last filesystem moment a reconcile acted on, and whether the work
        # it started is still owed: a watcher with no nursery yet, a default
        # watch not yet registered, or a subscription whose root is not there.
        self._moment: _FilesystemMoment | None = None
        self._moment_runs: tuple[tuple[RunRecord, ...], tuple[object, ...]] | None = (
            None
        )
        self._moment_subscriptions: (
            tuple[tuple[EventSubscriptionRecord, ...], frozenset[SubscriptionId]] | None
        ) = None
        self._reconcile_owed = False
        self._defaults_seen: (
            tuple[
                tuple[RunRecord, ...],
                tuple[EventSubscriptionRecord, ...],
                Mapping[RunId, Mapping[DataPlaneContentRoot, tuple[str, ...]]],
                Mapping[RunId, Mapping[DataPlaneContentRoot, FilesystemWatchSource]],
            ]
            | None
        ) = None

    def _index(
        self,
        state: ContextState,
        declared_targets: tuple[_DeclaredTarget, ...],
    ) -> None:
        """Re-derive watcher roots when Runs or Event records change."""

        signature = (state.runs, state.events.subscriptions, declared_targets)
        if (
            self._indexed_state is not None
            and self._indexed_state[0] is signature[0]
            and self._indexed_state[1] is signature[1]
            and self._indexed_state[2] is signature[2]
        ):
            return
        keys = {
            key
            for record in state.events.subscriptions
            if not self._is_runtime_instruction_watch(record)
            and (key := _root_key(record)) is not None
        }
        keys.update(target.key for target in declared_targets)
        self._indexed_state = signature
        self._active_keys = frozenset(keys)

    async def _desired_roots(self) -> frozenset[NativeNotificationRoot] | None:
        """The roots this Context's active file Events asked about.

        Each source names the root its patterns resolve against, and the same
        resolver answers here and in the filter, so a watched root and a
        matched root cannot disagree. Deriving the key set from current state
        keeps a root whose subscription is gone from surviving in an
        accumulated set. Agent Events are Context-owned and keep their roots
        after the registering Run settles. Runtime instruction Events are held
        only by their live Run and cannot keep a root after it settles. `None`
        means neither the Run nor Event records changed and every asked root
        already exists.
        """

        state = await self.runtime.current(self.context_id)
        declared_targets = await self._targets(state)
        self._index(state, declared_targets)
        candidates = {
            record.subscription.subscription_id: record
            for record in state.events.subscriptions
            if _root_key(record) is not None
            and not self._is_runtime_instruction_watch(record)
        }
        candidates.update(
            (target.record.subscription.subscription_id, target.record)
            for target in declared_targets
        )
        active_ids = frozenset(
            record.subscription.subscription_id for record in candidates.values()
        )
        for subscription_id in self._source_subscription_ids - active_ids:
            self._file_sources.release(self.context_id, subscription_id)
        runtime_runs: dict[SubscriptionId, set[RunId]] = {}
        for target in declared_targets:
            run_id = target.key[1]
            if run_id is not None:
                runtime_runs.setdefault(
                    target.record.subscription.subscription_id, set()
                ).add(run_id)
        next_runtime_runs = {
            subscription_id: frozenset(run_ids)
            for subscription_id, run_ids in runtime_runs.items()
        }
        for subscription_id, run_ids in self._runtime_source_runs.items():
            if next_runtime_runs.get(subscription_id) != run_ids:
                self._file_sources.release(self.context_id, subscription_id)
        self._source_subscription_ids = active_ids
        self._runtime_source_runs = next_runtime_runs
        resolved: dict[SubscriptionId, NativeNotificationRoot] = {}
        async with self._file_sources.hold_many(
            state, tuple(candidates.values())
        ) as held:
            for subscription_id, source in held.items():
                # Equal directory spellings do not make two separately
                # acquired subscription sources the same lifetime lease.
                resolved[subscription_id] = source.notification_root
        self._resolved_roots = resolved
        if len(resolved) < len(candidates):
            # A root not there yet, or not acquirable now, is asked for again
            # at the next advance, as every root was before advances were
            # told apart.
            self._reconcile_owed = True
        return frozenset(resolved.values())

    async def _runtime_sources(
        self,
        declared: Mapping[RunId, Mapping[DataPlaneContentRoot, tuple[str, ...]]],
    ) -> dict[RunId, dict[DataPlaneContentRoot, FilesystemWatchSource]]:
        sources: dict[RunId, dict[DataPlaneContentRoot, FilesystemWatchSource]] = {}
        for run_id, paths in declared.items():
            sources[run_id] = await self._file_sources.runtime_sources(
                self.context_id, run_id, tuple(paths)
            )
        return sources

    async def filesystem_moment(self) -> bool:
        """Whether this advance is a moment a watched file can have changed at.

        A Run starting, a Step exiting after Agent code ran, a Run settling, a
        file subscription registered or withdrawn, and a change of the file
        policy of this Context or an ancestor are such moments; the
        bookkeeping advances between them are not, and reconcile nothing.
        Notifications and watcher starts run the comparison themselves. Work a
        previous moment started and could not finish -- a watcher with no
        nursery yet, a default watch not yet registered, a subscription whose
        root does not exist yet -- is retried at every advance until it is
        done, as before.
        """

        state = await self.runtime.current(self.context_id)
        runs = self._moment_runs
        if runs is None or runs[0] is not state.runs:
            live = tuple(
                (run.invocation.run_id, run.phase, run.transition_message_id)
                for run in state.runs
                if run.phase not in SETTLED_RUN_PHASES
            )
            runs = (state.runs, live)
            self._moment_runs = runs
        subscriptions = self._moment_subscriptions
        if subscriptions is None or subscriptions[0] is not state.events.subscriptions:
            active = frozenset(
                record.subscription.subscription_id
                for record in state.events.subscriptions
                if _root_key(record) is not None
            )
            subscriptions = (state.events.subscriptions, active)
            self._moment_subscriptions = subscriptions
        policy: CurrentFilePolicy | None = None
        if runs[1] or subscriptions[1]:
            try:
                policy = await self._file_sources.current_policy(state)
            except ContextCommandRefused:
                # A lineage that cannot be read now is not a settled moment;
                # the full reconcile reports it as it always has.
                self._moment = None
                return True
        moment: _FilesystemMoment = (runs[1], subscriptions[1], policy)
        if moment == self._moment and not self._reconcile_owed:
            return False
        self._moment = moment
        self._reconcile_owed = False
        return True

    async def reconcile_default_subscriptions(self) -> None:
        """Give every live Run the resident-content watches it starts with.

        The Context owns one subscription per root. Each live execution binds
        that subscription to its current paths, so a later execution reuses
        the record without retaining the preceding execution's workspace.
        """

        state = await self.runtime.current(self.context_id)
        declared = {
            run.invocation.run_id: _declared_watch_paths(await self.declarations(run))
            for run in state.runs
            if run.phase not in SETTLED_RUN_PHASES
        }
        sources = await self._runtime_sources(declared)
        seen = (
            state.runs,
            state.events.subscriptions,
            declared,
            sources,
        )
        previous = self._defaults_seen
        if (
            previous is not None
            and previous[0] is seen[0]
            and previous[1] is seen[1]
            and previous[2] == declared
            and previous[3] == sources
        ):
            return
        self._defaults_seen = seen
        known = {
            record.subscription.subscription_id for record in state.events.subscriptions
        }
        for run in state.runs:
            if run.phase in SETTLED_RUN_PHASES:
                continue
            run_id = run.invocation.run_id
            for root, paths in declared[run.invocation.run_id].items():
                filesystem_source = sources[run_id].get(root)
                if filesystem_source is None:
                    self._defaults_seen = None
                    continue
                subscription_id = default_watch_id(root, filesystem_source)
                if subscription_id in known:
                    continue
                registered = await self._register_default_subscription(
                    subscription_id=subscription_id,
                    registered_by_run_id=run_id,
                    root=root,
                    paths=paths,
                    filesystem_source=filesystem_source,
                )
                if not registered:
                    self._defaults_seen = None
                    self._reconcile_owed = True
                else:
                    known.add(subscription_id)

    async def _register_default_subscription(
        self,
        *,
        subscription_id: SubscriptionId,
        registered_by_run_id: RunId,
        root: DataPlaneContentRoot,
        paths: tuple[str, ...],
        filesystem_source: FilesystemWatchSource,
    ) -> bool:
        occurred_at = self.runtime.command_time()
        command_id = CommandId(
            derive_intent_digest(
                "default-instruction-watch",
                str(self.context_id),
                str(subscription_id),
            )
        )
        command = Command(
            command_id=command_id,
            name=REGISTER_EVENT_SUBSCRIPTION,
            data=RegisterEventSubscription(
                subscription=EventSubscription(
                    subscription_id=subscription_id,
                    owner_context_id=self.context_id,
                    registered_by_run_id=registered_by_run_id,
                    source=FileEventSource(
                        root=root,
                        paths=paths,
                        changes=(FileChangeKind.MODIFIED, FileChangeKind.CREATED),
                        recursive=False,
                    ),
                    action=MsgActionSpec(text=_DEFAULT_INSTRUCTION_MESSAGE),
                    origin=EventSubscriptionOrigin.RUNTIME,
                    filesystem_source=filesystem_source,
                ),
                event_message_id=derive_message_id(command_id, 0),
                schedule_message_id=None,
                occurred_at=occurred_at,
            ),
        )
        await self.runtime.submit(
            self.context_id, command, deadline=self.runtime.new_deadline()
        )
        return True

    async def _targets(self, state: ContextState) -> tuple[_DeclaredTarget, ...]:
        """The live Runs' active default watches, re-derived only on a change.

        Compared by identity, as the default-subscription pass compares: an
        advance that replaced neither the Run nor the subscription records
        nor the declarations reuses the targets it already has, so an
        unchanged advance costs the live Runs' paths and nothing per ended
        Run.
        """

        declared = {
            run.invocation.run_id: _declared_watch_paths(await self.declarations(run))
            for run in state.runs
            if run.phase not in SETTLED_RUN_PHASES
        }
        sources = await self._runtime_sources(declared)
        seen = (state.runs, state.events.subscriptions, declared, sources)
        previous = self._declared_targets_seen
        if (
            previous is not None
            and previous[0] is seen[0]
            and previous[1] is seen[1]
            and previous[2] == declared
            and previous[3] == sources
        ):
            return self._declared_targets
        self._declared_targets_seen = seen
        by_id = {
            record.subscription.subscription_id: record
            for record in state.events.subscriptions
        }
        targets: list[_DeclaredTarget] = []
        for run in state.runs:
            if run.phase in SETTLED_RUN_PHASES:
                continue
            for root, paths in declared[run.invocation.run_id].items():
                filesystem_source = sources[run.invocation.run_id].get(root)
                if filesystem_source is None:
                    continue
                record = by_id.get(default_watch_id(root, filesystem_source))
                if record is None or _root_key(record) is None:
                    continue
                if record.subscription.filesystem_source != filesystem_source:
                    continue
                source = record.subscription.source
                if not isinstance(source, FileEventSource):
                    continue
                targets.append(
                    _DeclaredTarget(
                        record=record,
                        key=(source.root, run.invocation.run_id, None),
                        paths=paths,
                        changes=frozenset(source.changes),
                    )
                )
        self._declared_targets = tuple(targets)
        return self._declared_targets

    @staticmethod
    def _is_runtime_instruction_watch(record: EventSubscriptionRecord) -> bool:
        """Whether the runtime, rather than an Agent, registered this watch."""

        return record.subscription.origin is EventSubscriptionOrigin.RUNTIME and str(
            record.subscription.subscription_id
        ).startswith(RUNTIME_INSTRUCTION_WATCH_ID_PREFIX)

    def _agent_subscriptions(
        self, state: ContextState
    ) -> Mapping[SubscriptionId, _AgentTarget]:
        """The Agent's active file Events, re-derived on a change.

        Agent Event ownership lasts for the Context, even after the Run that
        registered one settles. Runtime instruction watches are excluded here
        and are evaluated only for their live Run by `_targets`.
        """

        seen = state.events.subscriptions
        previous = self._agent_targets_seen
        if previous is seen:
            return self._agent_targets
        self._agent_targets_seen = seen
        targets: dict[SubscriptionId, _AgentTarget] = {}
        for record in state.events.subscriptions:
            key = _root_key(record)
            source = record.subscription.source
            if (
                key is None
                or not isinstance(source, FileEventSource)
                or self._is_runtime_instruction_watch(record)
            ):
                continue
            subscription_id = record.subscription.subscription_id
            targets[subscription_id] = _AgentTarget(
                record=record,
                key=key,
                directories=_compared_directories(source),
                changes=frozenset(source.changes),
            )
            owed_since_registration = (
                record.fire_count == 0
                if self._known_subscriptions is None
                else subscription_id not in self._known_subscriptions
            )
            if owed_since_registration and subscription_id not in self._registered_ns:
                self._awaiting_registration[subscription_id] = (
                    record.registered_message_id
                )
        self._known_subscriptions = frozenset(
            record.subscription.subscription_id for record in state.events.subscriptions
        )
        for slot in tuple(self._directories_observed):
            if slot[0] not in targets:
                del self._directories_observed[slot]
        for subscription_id in tuple(self._awaiting_registration):
            if subscription_id not in targets:
                del self._awaiting_registration[subscription_id]
        self._agent_targets = targets
        return targets

    async def _read_registration_times(self) -> None:
        """Learn when each subscription owed a first judgement was registered.

        One read of the registration Messages past the last one read, so the
        cost follows the subscriptions registered since and not the Context's
        history. The log can hold a registration the state this binding last
        saw does not yet list, as when one Step registers several, so every
        time read is kept by its Message until its subscription is looked at.
        """

        while True:
            resolved = [
                subscription_id
                for subscription_id, message_id in self._awaiting_registration.items()
                if message_id in self._registration_times
            ]
            for subscription_id in resolved:
                message_id = self._awaiting_registration.pop(subscription_id)
                self._registered_ns[subscription_id] = self._registration_times.pop(
                    message_id
                )
            if not self._awaiting_registration:
                return
            page = await self.runtime.read_by_name(
                self.context_id,
                EVENT_SUBSCRIPTION_REGISTERED,
                after=self._registrations_read,
                limit=256,
            )
            if not page:
                return
            for position, _, message in page:
                self._registrations_read = position
                self._registration_times[message.meta.id] = int(
                    float(message.meta.at) * 1_000_000_000
                )

    async def _declared_changes(
        self, state: ContextState
    ) -> list[tuple[EventSubscriptionRecord, str, FileChangeKind]]:
        fires: list[tuple[EventSubscriptionRecord, str, FileChangeKind]] = []
        observed: dict[tuple[SubscriptionId, _RootKey, str], _Observation] = {}
        for target in await self._targets(state):
            async with self._file_sources.hold(state, target.record) as source:
                if source is None:
                    continue
                for relative_path in target.paths:
                    current = _observe(source, relative_path)
                    slot = (
                        target.record.subscription.subscription_id,
                        target.key,
                        relative_path,
                    )
                    previous = self._observed.get(slot)
                    observed[slot] = current
                    if previous is None:
                        continue
                    change = _change_between(previous, current)
                    if change is not None and change in target.changes:
                        fires.append((target.record, relative_path, change))
        self._observed = observed
        return fires

    async def _agent_changes(
        self, state: ContextState
    ) -> list[tuple[EventSubscriptionRecord, str, FileChangeKind]]:
        """Compare every directory an Agent's patterns name with its last reading.

        A directory read for the first time is the baseline, except for a
        subscription registered under this binding or found unfired when the
        binding first looked, as after a Host restart: an entry written since
        its registration is a change the subscription was already owed. That
        reading cannot tell a creation from a modification, so it reports
        `created` unless the subscription asks only for `modified`. A
        subscription found already fired takes the baseline, so a restart alone
        never fires it again. A directory over the limit, or back under it, is
        taken as it stands.
        """

        fires: list[tuple[EventSubscriptionRecord, str, FileChangeKind]] = []
        for subscription_id, target in self._agent_subscriptions(state).items():
            if subscription_id in self._awaiting_registration:
                continue
            for compared in target.directories:
                slot = (subscription_id, compared.directory)
                previous = self._directories_observed.get(slot)
                async with self._file_sources.hold(state, target.record) as source:
                    if source is None:
                        continue
                    current = _observe_directory(source, compared)
                self._directories_observed[slot] = current
                if isinstance(current, _OverLimit):
                    if not isinstance(previous, _OverLimit):
                        logger.warning(
                            "[event_source_binding] directory over the comparison "
                            "limit; its patterns follow notifications only | "
                            "context_id={} subscription_id={} directory={!r} limit={}",
                            self.context_id,
                            subscription_id,
                            compared.directory,
                            COMPARED_DIRECTORY_ENTRY_LIMIT,
                        )
                    continue
                if isinstance(previous, _OverLimit):
                    continue
                prefix = f"{compared.directory}/" if compared.directory else ""
                if previous is None:
                    registered_ns = self._registered_ns.get(subscription_id)
                    if registered_ns is None:
                        continue
                    written_since = registered_ns - _REGISTRATION_SLACK_NS
                    owed_change = (
                        FileChangeKind.CREATED
                        if FileChangeKind.CREATED in target.changes
                        else FileChangeKind.MODIFIED
                    )
                    changed = [
                        (name, owed_change)
                        for name, entry in sorted(current.items())
                        if entry.mtime_ns >= written_since
                    ]
                else:
                    changed = [
                        (
                            name,
                            FileChangeKind.MODIFIED
                            if name in previous
                            else FileChangeKind.CREATED,
                        )
                        for name, entry in sorted(current.items())
                        if previous.get(name) != entry
                    ]
                    changed.extend(
                        (name, FileChangeKind.DELETED)
                        for name in sorted(previous)
                        if name not in current
                    )
                fires.extend(
                    (target.record, f"{prefix}{name}", change)
                    for name, change in changed
                    if change in target.changes
                )
        return fires

    def _is_compared(self, record: EventSubscriptionRecord, relative_path: str) -> bool:
        """Whether the comparison, not a notification, fires this path.

        True for an entry of a directory this subscription compares, unless
        that directory is over the limit as of its last reading.
        """

        target = self._agent_targets.get(record.subscription.subscription_id)
        if target is None:
            return False
        directory, _, name = relative_path.rpartition("/")
        return any(
            compared.directory == directory
            and compared.names_entry(name)
            and not isinstance(
                self._directories_observed.get(
                    (record.subscription.subscription_id, directory)
                ),
                _OverLimit,
            )
            for compared in target.directories
        )

    async def announce_compared_changes(self) -> None:
        """Fire every compared path that changed since it was last read.

        A notification can be lost -- macOS FSEvents drops them under load and
        says nothing -- so for declared resident content, and for a pattern
        that names one directory's own entries, the comparison is what fires
        and a notification is only one of the moments that run it. Every
        observation is recorded before the first submission awaits, so a
        trigger that runs meanwhile finds the change already taken and one
        change fires once. This is the one comparison: a further moment to
        run it is one more call of this.
        """

        if self._closing:
            return
        with self._file_sources.compilation_pass():
            await self._announce_compared_changes()

    async def _announce_compared_changes(self) -> None:
        async with self._comparison_lock:
            if self._closing:
                return
            state = await self.runtime.current(self.context_id)
            await self._targets(state)
            self._agent_subscriptions(state)
            if self._awaiting_registration:
                await self._read_registration_times()
                if self._closing:
                    return
                state = await self.runtime.current(self.context_id)
            # A resident-content watch lasts only while its execution is live,
            # and an execution that parks right after writing its instructions
            # would end the watch inside the settle window. Its fire only tells
            # the Agent that the next Step reads them again, so it fires when
            # the comparison sees the change; an Agent's file fires settle.
            declared = await self._declared_changes(state)
            fires = await self._agent_changes(state)
            rearmed = await self._rewatch_kernel()
        for record, relative_path, change in declared:
            await self._submit(record, relative_path, change)
        for record, relative_path, change in fires:
            await self._offer(record, relative_path, change)
        if rearmed:
            await self.announce_compared_changes()
        frame = self._census_frame
        if self._census_owed and frame is not None:
            # A census holds the census lock, and this may run inside one: the
            # owed census is a task of its own that waits for the lock.
            scope = self._take_owed_census()
            if self._task_group is not None:
                self._task_group.start_soon(self._census_on_kernel, frame, scope)
        await self._settle()

    async def reconcile_watches(self) -> None:
        """Replace the watcher whenever the derived set of roots changes.

        A watcher's path set is fixed when it is created, so a change to the
        set is a replacement rather than an edit. The previous watcher is
        stopped and awaited before the next one starts, since two watchers over
        the same root would deliver one change twice and nothing downstream
        deduplicates.
        """

        if self._degraded or self._closing:
            return
        task_group = self._task_group
        if task_group is None:
            # `start` reports the binding started before `run` has opened the
            # nursery, so a reconcile can arrive first. Recording the set here
            # would make the next call see nothing to do and leave the Context
            # watching nothing for the rest of its life.
            self._reconcile_owed = True
            return
        async with self._comparison_lock:
            desired = await self._desired_roots()
        if desired is None or desired == self._roots:
            return
        await self._halt_watch()
        if self._closing:
            return
        self._roots = desired
        if not desired:
            return
        self._stop_watch = anyio.Event()
        self._watch_stopped = anyio.Event()
        task_group.start_soon(
            self._watch,
            tuple(sorted(desired, key=lambda root: root.token)),
            self._stop_watch,
            self._watch_stopped,
        )

    async def reconcile_kernel_watches(self) -> None:
        """Hold the kernel notifications for the active Agent subscriptions.

        Runs on every reconcile, before the comparison, so a directory a new
        subscription names is notified before its first reading.
        """

        if self._kernel is None or self._closing:
            return
        async with self._comparison_lock:
            self._agent_subscriptions(await self.runtime.current(self.context_id))
            await self._rewatch_kernel()

    async def _rewatch_kernel(self) -> bool:
        """Point the kernel notifications at what the comparison reads now.

        Derived from the same active Agent subscriptions, resolved roots and
        last readings the comparison uses, so the paths notified and the paths
        compared cannot disagree: every compared directory that exists, the
        directory each wildcard pattern's literal prefix names and the
        directories below it the last census read, and every entry the last
        comparison reading holds. Whether a path not held before is now held,
        since a change made between that reading and the new notification is
        reported by neither. A newly held subdirectory also owes a census.
        """

        kernel = self._kernel
        if kernel is None or self._closing:
            return False
        directories: dict[Path, int] = {}
        subdirectories: dict[Path, int] = {}
        entries: dict[Path, int] = {}
        census_paths: set[Path] = set()
        state = await self.runtime.current(self.context_id)
        self._agent_subscriptions(state)
        with ExitStack() as release:
            for target in self._agent_targets.values():
                async with self._file_sources.hold(state, target.record) as source:
                    if source is None:
                        continue
                    root = Path(source.notification_root.token)
                    for compared in target.directories:
                        directory = root / compared.directory
                        try:
                            with source.borrow_directory(compared.directory) as held:
                                descriptor = os.dup(held)
                                release.callback(os.close, descriptor)
                                directories[directory] = descriptor
                        except (FileNotFoundError, NotADirectoryError):
                            continue
            capacity = kernel.entry_capacity
            for subscription_id, target in self._agent_targets.items():
                source_record = target.record.subscription.source
                if not isinstance(source_record, FileEventSource):
                    continue
                prefixes = _literal_prefixes(source_record)
                if not prefixes:
                    continue
                known = self._census_directories.get(subscription_id)
                if known is None:
                    known = frozenset()
                    if subscription_id not in self._census_asked:
                        self._census_asked.add(subscription_id)
                        self._census_owed = True
                        self._census_owed_listings = None
                cached = self._subdirectory_cache.get(subscription_id)
                if cached is None or cached[0] is not known or cached[1] != prefixes:
                    cached = (
                        known,
                        prefixes,
                        _kernel_subdirectories(prefixes, known),
                    )
                    self._subdirectory_cache[subscription_id] = cached
                relatives = cached[2]
                for start in range(0, len(relatives), _KERNEL_PAGE):
                    # Never retain current authority across this cooperative
                    # yield: each page of directories is acquired afresh.
                    await checkpoint()
                    async with self._file_sources.hold(state, target.record) as source:
                        if source is None:
                            break
                        root = Path(source.notification_root.token)
                        for relative in relatives[start : start + _KERNEL_PAGE]:
                            path = root / relative
                            census_paths.add(path)
                            if path in directories or path in subdirectories:
                                continue
                            if len(subdirectories) >= capacity:
                                continue
                            try:
                                with source.borrow_directory(relative) as held:
                                    descriptor = os.dup(held)
                                    release.callback(os.close, descriptor)
                                    subdirectories[path] = descriptor
                            except (FileNotFoundError, NotADirectoryError):
                                census_paths.discard(path)
            for subscription_id, target in self._agent_targets.items():
                wanted: list[tuple[str, Path]] = []
                async with self._file_sources.hold(state, target.record) as source:
                    if source is None:
                        continue
                    token = source.notification_root.token
                    for compared in target.directories:
                        directory = Path(token) / compared.directory
                        if directory not in directories:
                            continue
                        reading = self._directories_observed.get(
                            (subscription_id, compared.directory)
                        )
                        if (
                            FileChangeKind.MODIFIED not in target.changes
                            or reading is None
                            or isinstance(reading, _OverLimit)
                        ):
                            continue
                        wanted.extend(
                            (
                                f"{compared.directory}/{name}"
                                if compared.directory
                                else name,
                                directory / name,
                            )
                            for name in reading
                        )
                for start in range(0, len(wanted), _KERNEL_PAGE):
                    if len(entries) >= capacity - len(subdirectories):
                        break
                    # Never retain current authority across this cooperative
                    # yield: each page of entries is acquired afresh.
                    await checkpoint()
                    async with self._file_sources.hold(state, target.record) as source:
                        if source is None or source.notification_root.token != token:
                            break
                        for relative, path in wanted[start : start + _KERNEL_PAGE]:
                            if len(entries) >= capacity - len(subdirectories):
                                break
                            try:
                                metadata = source.observe(relative)
                                if metadata is None or metadata.is_symlink:
                                    continue
                                with source.borrow_entry(relative) as held:
                                    descriptor = os.dup(held)
                                    release.callback(os.close, descriptor)
                                    entries[path] = descriptor
                            except (FileNotFoundError, NotADirectoryError):
                                continue
            self._census_paths = frozenset(census_paths)
            opened, opened_subdirectories = kernel.watch(
                directories, subdirectories, entries, self.context_id
            )
            if opened_subdirectories:
                self._census_owed = True
                if self._census_owed_listings is not None:
                    self._census_owed_listings.update(
                        _census_location(path) for path in opened_subdirectories
                    )
            return opened

    def _take_owed_census(self) -> _CensusScope | None:
        """Consume the owed census: what it reads, `None` for the whole tree."""

        listings, self._census_owed_listings = self._census_owed_listings, set()
        self._census_owed = False
        return None if listings is None else _CensusScope(frozenset(listings))

    async def _follow_kernel(self, kernel: _KernelWatches) -> None:
        """Run the comparison whenever a compared directory or entry changes."""

        while True:
            await anyio.wait_readable(kernel.fileno())
            ready = kernel.drain()
            frame = self._census_frame
            changed = ready & self._census_paths
            if (
                frame is not None
                and changed
                and await self._census_on_kernel(
                    frame,
                    _CensusScope(frozenset(map(_census_location, changed))),
                )
            ):
                continue
            await self.announce_compared_changes()

    async def _census_on_kernel(
        self, frame: _CensusFrame, scope: _CensusScope | None
    ) -> bool:
        """Take the census a kernel notification for a wildcard directory owes.

        A directory below a wildcard pattern's literal prefix changed, and a
        file written into it, or a directory made in it, is matched only from
        what the census reads: the census lists the directories `scope` names
        again, or reads the whole tree for `None`. Returns whether the running
        watcher took it; the census runs the comparison too, as every hint does.
        """

        async with self._census_lock:
            if frame.closed:
                return False
            try:
                frame.previous = await self._follow_hints(
                    frame.roots,
                    frame.notifier,
                    (),
                    frame.previous,
                    frame.watch_filter,
                    scope,
                )
            except OSError as error:
                await self._degrade(error, frame.roots[0].host_path)
        return True

    async def _halt_watch(self) -> None:
        """Stop the running watcher and wait for it to leave."""

        if self._stop_watch is None:
            return
        self._stop_watch.set()
        if self._watch_stopped is not None:
            await self._watch_stopped.wait()
        self._stop_watch = None
        self._watch_stopped = None

    async def _watch(
        self,
        roots: tuple[NativeNotificationRoot, ...],
        stop: anyio.Event,
        stopped: anyio.Event,
    ) -> None:
        """Receive OS hints, with every tree observation inside source authority.

        Linux watches each authorized directory FD before enumerating it. Mac
        FSEvents supplies names without a client-side recursive walk. A census
        after arming closes the installation window, discovers new directories,
        and supplies changes when the OS coalesces or loses precise names. All
        further censuses follow a notification, an OS hint or, on macOS, a
        kernel notification for a directory below a wildcard pattern's prefix;
        none is a timed poll.
        """

        async def stop_notifications(group: TaskGroup) -> None:
            await stop.wait()
            group.cancel_scope.cancel()

        try:
            async with NativeNotifications(roots) as notifier:
                frame = _CensusFrame(roots, notifier, DefaultFilter(), {})
                try:
                    async with self._census_lock:
                        frame.previous = await self._install(roots, notifier)
                        self._census_frame = frame
                        owed = {
                            (token, relative, change)
                            for token, relative, change in self._owed_census_changes(
                                frame.previous
                            )
                            if frame.watch_filter(change, relative)
                        }
                        if owed:
                            await self._admit(owed)
                    await self._source_restored()
                    async with anyio.create_task_group() as group:
                        group.start_soon(stop_notifications, group)
                        try:
                            while True:
                                hints = await notifier.receive()
                                if not self._hints_may_change_a_watch(hints):
                                    continue
                                async with self._census_lock:
                                    frame.previous = await self._follow_hints(
                                        roots,
                                        notifier,
                                        hints,
                                        frame.previous,
                                        frame.watch_filter,
                                        _hint_scope(hints),
                                    )
                        except OSError as error:
                            await self._degrade(error, roots[0].host_path)
                            group.cancel_scope.cancel()
                finally:
                    # No kernel notification may census through a notifier that
                    # is about to close: wait out one that is running.
                    with anyio.CancelScope(shield=True):
                        async with self._census_lock:
                            frame.closed = True
                            if (
                                self._census_tree is not None
                                and self._census_tree.notifier is notifier
                            ):
                                self._census_tree = None
                            if self._census_frame is frame:
                                self._census_frame = None
                                # No census reads the tree until the next
                                # watcher's first one, and no notification
                                # reports what changed meanwhile: that census
                                # judges each subscription this one read
                                # against this reading.
                                read = self._census_judged.intersection(
                                    self._census_directories
                                )
                                for subscription_id in read:
                                    self._census_baselines[subscription_id] = (
                                        frame.previous
                                    )
                                self._census_judged -= read
        except (OSError, WatchfilesRustInternalError) as error:
            await self._degrade(error, roots[0].host_path)
        finally:
            stopped.set()

    async def _install(
        self, roots: tuple[NativeNotificationRoot, ...], notifier: NativeNotifications
    ) -> dict[tuple[str, str], _Present]:
        """Arm a new watcher and compare, in one derivation pass.

        Directories installed early in the first traversal can change before
        its last directory is armed. Census again to arm them, and compare once
        after arming. What differs between the two censuses is not a
        notification: it runs the comparison, which fires the patterns it
        holds, and never fires a pattern that follows notifications only: a
        recursive pattern is not compared, so only a real notification may fire
        it. Installation is one moment, so its censuses and comparisons derive
        each watch profile once; every held source is still checked at each
        acquisition.
        """

        self._installing = True
        try:
            with self._file_sources.compilation_pass():
                await self._notification_census(roots, notifier)
                await self.announce_compared_changes()
                current = await self._notification_census(roots, notifier)
                await self.announce_compared_changes()
                while await self._rewatch_after_census():
                    # Installation reads the whole tree each time: what it owes
                    # is taken here, not by a narrower census later.
                    self._take_owed_census()
                    current = await self._notification_census(roots, notifier)
                    await self.announce_compared_changes()
        finally:
            self._installing = False
            for subscription_id, owed in self._install_owed.items():
                self._census_judged.add(subscription_id)
                self._census_baselines.pop(subscription_id, None)
                self._census_owed_entries.update(owed)
            self._install_owed.clear()
        return current

    async def _rewatch_after_census(self) -> bool:
        """Arm the kernel notifications the last census made possible.

        Whether a directory was newly armed, in which case a change made
        between that census and its notification was reported by neither and
        the census is owed once more. A directory is armed only once, so this
        ends when the tree is armed or the budget is spent.
        """

        if self._kernel is None or self._closing:
            return False
        async with self._comparison_lock:
            if self._closing:
                return False
            # During installation the frame is unpublished, so the
            # installation loop also consumes debt from its comparisons.
            await self._rewatch_kernel()
        return self._census_owed

    def _hints_may_change_a_watch(
        self, hints: tuple[NativeNotificationHint, ...]
    ) -> bool:
        """Whether one of these hints can name something a watch reads.

        A resident-content watch compares only its declared paths' own
        entries, and only the comparison fires it, so a name below such a
        root that is neither a declared path, its ancestor nor its direct
        entry changes nothing it reads: the Run's own writes into its working
        directory are such names. An unnamed hint, a hint from a root another
        subscription watches, and the root itself always run the census and
        the comparison, as every hint did before.
        """

        declared: dict[str, set[str]] = {}
        for target in self._declared_targets:
            if not self._is_runtime_instruction_watch(target.record):
                continue
            root = self._resolved_roots.get(target.record.subscription.subscription_id)
            if root is not None:
                declared.setdefault(root.token, set()).update(target.paths)
        for hint in hints:
            token, relative = hint.source_token, hint.relative
            if token is None or relative is None or token not in declared:
                return True
            if any(_names_a_declared_entry(relative, path) for path in declared[token]):
                return True
        return False

    async def _follow_hints(
        self,
        roots: tuple[NativeNotificationRoot, ...],
        notifier: NativeNotifications,
        hints: tuple[NativeNotificationHint, ...],
        previous: Mapping[tuple[str, str], _Present],
        watch_filter: DefaultFilter,
        scope: _CensusScope | None,
    ) -> dict[tuple[str, str], _Present]:
        """Census, compare and match one batch of hints in one derivation pass.

        The census reads again what `scope` names, or the whole tree for
        `None`. The census, the comparison and the matching share one pass, so
        a notification derives each watch profile once; the next notification
        derives afresh.
        """

        with self._file_sources.compilation_pass():
            current = await self._notification_census(roots, notifier, scope)
            batch = self._notification_changes(previous, current)
            # An owed entry that also changed since the last census is in the
            # batch already, as that change.
            batch.update(
                (token, relative, change)
                for token, relative, change in self._owed_census_changes(current)
                if previous.get((token, relative)) == current[(token, relative)]
            )
            changed = {(token, relative) for token, relative, _ in batch}
            raw: dict[tuple[str, str], Change] = {}
            for hint in hints:
                if (
                    hint.source_token is not None
                    and hint.relative is not None
                    and hint.change is not None
                ):
                    key = (hint.source_token, hint.relative)
                    if key not in changed and (
                        key not in current
                        or self._fired_readings.get(key) != current[key]
                    ):
                        previous_hint = raw.get(key)
                        if previous_hint is None or hint.change is not Change.modified:
                            raw[key] = hint.change
            batch.update(
                (token, relative, change) for (token, relative), change in raw.items()
            )
            filtered = {
                (token, relative, change)
                for token, relative, change in batch
                if watch_filter(change, relative)
            }
            if filtered:
                await self._admit(filtered)
            else:
                await self.announce_compared_changes()
        if await self._rewatch_after_census():
            return await self._follow_hints(
                roots,
                notifier,
                (),
                current,
                watch_filter,
                self._take_owed_census(),
            )
        return current

    async def _notification_census(
        self,
        roots: tuple[NativeNotificationRoot, ...],
        notifier: NativeNotifications,
        scope: _CensusScope | None = None,
    ) -> dict[tuple[str, str], _Present]:
        """Build the notification frontier through fresh canonical authorization.

        There is no comparison-entry cap here: wildcard directories and the
        existing over-limit fast-path fallback remain observable. A denied or
        replaced branch contributes neither metadata nor a Linux watch. The
        source's dedicated traversal rejects every descendant symlink. With a
        scope, what the last census of this watcher read stands for everything
        the scope does not name.
        """
        with self._file_sources.compilation_pass():
            return await self._notification_census_pass(roots, notifier, scope)

    async def _notification_census_pass(
        self,
        roots: tuple[NativeNotificationRoot, ...],
        notifier: NativeNotifications,
        scope: _CensusScope | None,
    ) -> dict[tuple[str, str], _Present]:
        state = await self.runtime.current(self.context_id)
        records = {
            record.subscription.subscription_id: record
            for record in state.events.subscriptions
            if _root_key(record) is not None
        }
        records.update(
            (target.record.subscription.subscription_id, target.record)
            for target in await self._targets(state)
        )
        instruction_watches = frozenset(
            subscription_id
            for subscription_id, record in records.items()
            if self._is_runtime_instruction_watch(record)
        )
        kept = (
            self._census_tree.subscriptions
            if scope is not None
            and self._census_tree is not None
            and self._census_tree.notifier is notifier
            else {}
        )
        trees: dict[SubscriptionId, _TreeReading] = {}
        armed: dict[SubscriptionId, str] = {}
        # Each directory is read under acquisitions of its own, one page each.
        work: deque[tuple[SubscriptionId, str, bool]] = deque()
        async with self._file_sources.hold_many(state, tuple(records.values())) as held:
            for subscription_id in records:
                source = held.get(subscription_id)
                if source is None or source.notification_root not in roots:
                    continue
                token = source.notification_root.token
                if subscription_id in instruction_watches:
                    # A resident-content watch serves the fixed files its
                    # declarations name at the top of its root, and the
                    # comparison alone fires it. A notification only runs that
                    # comparison, so its census arms the root itself and reads
                    # none of the tree below it.
                    try:
                        with source.notification_directory() as held_root:
                            notifier.watch_directory(token, "", held_root)
                    except PermissionError:
                        continue
                    except OSError as error:
                        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                            continue
                        raise
                    armed[subscription_id] = token
                    continue
                inputs = source.decision_inputs
                previous = kept.get(subscription_id)
                plan = (
                    previous.plan(scope)
                    if scope is not None
                    and previous is not None
                    and previous.token == token
                    and previous.decision_inputs == inputs
                    else None
                )
                if previous is None or plan is None:
                    trees[subscription_id] = _TreeReading(token, inputs, {}, {})
                    work.append((subscription_id, "", False))
                    continue
                tree = previous.copy()
                listings, subtrees = plan
                for subtree in subtrees:
                    tree.forget(subtree)
                trees[subscription_id] = tree
                work.extend(
                    (subscription_id, listing, bool(listing))
                    for listing in sorted(listings)
                )
        while work:
            # Never retain current authority across this cooperative yield.
            await checkpoint()
            subscription_id, directory, observe_itself = work.popleft()
            tree = trees[subscription_id]
            entries = await self._census_listing(
                state,
                records[subscription_id],
                roots,
                notifier,
                tree,
                directory,
                observe_itself=observe_itself,
            )
            if entries is None:
                tree.forget(directory)
                continue
            work.extend(
                (subscription_id, child, False)
                for child in tree.relist(directory, entries)
            )
        await checkpoint()
        observed: dict[tuple[str, str], _Present] = {}
        watched: set[tuple[str, str]] = set()
        kept_next: dict[SubscriptionId, _TreeReading] = {}
        async with self._file_sources.hold_many(state, tuple(records.values())) as held:
            for subscription_id, source in held.items():
                if source.notification_root not in roots:
                    continue
                tree = trees.get(subscription_id)
                if tree is not None:
                    observed.update(tree.readings)
                    watched.update((tree.token, listed) for listed in tree.directories)
                    if source.decision_inputs == tree.decision_inputs:
                        kept_next[subscription_id] = tree
                elif subscription_id in armed:
                    watched.add((armed[subscription_id], ""))
        notifier.retain_directories(frozenset(watched))
        self._census_tree = _CensusTree(notifier, kept_next)
        directories = {
            subscription_id: frozenset(tree.directories)
            for subscription_id, tree in trees.items()
            if tree.directories
        }
        directories.update(
            (subscription_id, frozenset(("",))) for subscription_id in armed
        )
        self._census_directories = directories
        self._judge_first_census(
            {
                subscription_id: trees[subscription_id].readings
                if subscription_id in trees
                else {}
                for subscription_id in records
            }
        )
        return observed

    async def _census_listing(
        self,
        state: ContextState,
        record: EventSubscriptionRecord,
        roots: tuple[NativeNotificationRoot, ...],
        notifier: NativeNotifications,
        tree: _TreeReading,
        directory: str,
        *,
        observe_itself: bool,
    ) -> list[FileWatchEntry] | None:
        """One directory's authorized entries, a page per acquisition.

        Every page acquires the subscription's source afresh and is bracketed
        by the directory's acquisition, and the loop is yielded between pages,
        never with authority held. A page that fails discards the directory's
        whole listing, as a directory replaced between pages restarts it.
        With `observe_itself`, the directory's own entry is read again too, as
        its parent's listing would. `None` when the directory cannot be read.
        """

        entries: list[FileWatchEntry] = []
        rest: FileWatchListing | None = None
        restarts = 0
        while True:
            async with self._file_sources.hold(state, record) as source:
                if (
                    source is None
                    or source.notification_root not in roots
                    or source.notification_root.token != tree.token
                ):
                    return None
                page: FileWatchPage | None
                try:
                    if rest is None:
                        if observe_itself:
                            key = (tree.token, directory)
                            try:
                                itself = source.notification_observe(directory)
                            except PermissionError:
                                tree.readings.pop(key, None)
                                raise
                            if itself is None:
                                tree.readings.pop(key, None)
                            else:
                                tree.readings[key] = _Present(
                                    itself.size, itself.mtime_ns
                                )
                        page = source.notification_page(
                            directory,
                            watch_directory=partial(
                                notifier.watch_directory, tree.token, directory
                            ),
                            limit=_CENSUS_PAGE,
                        )
                    else:
                        page = source.notification_page_after(rest, limit=_CENSUS_PAGE)
                except PermissionError:
                    return None
                except OSError as error:
                    if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        return None
                    raise
            if page is None:
                restarts += 1
                if restarts > _CENSUS_RESTARTS:
                    return None
                entries.clear()
                rest = None
            else:
                entries.extend(page.entries)
                rest = page.rest
                if rest is None:
                    return entries
            # Never retain current authority across this cooperative yield.
            await checkpoint()

    def _judge_first_census(
        self, readings: Mapping[SubscriptionId, Mapping[tuple[str, str], _Present]]
    ) -> None:
        """Owe a subscription what changed before its census could see it.

        A busy Host can arm a watch after its Agent has parked, and a census
        reads what is there as the baseline no notification reports. As in the
        comparison, a subscription registered under this binding, or found
        unfired when it first looked, is owed every entry written since its
        registration; one found already fired takes the baseline. A watcher is
        replaced whenever its roots change, as when a parked Run's own roots
        drop, and a subscription the replaced watcher read is owed every entry
        that differs from its last census.
        """

        for subscription_id in self._census_baselines.keys() - readings.keys():
            # The subscription ended before a census read it again.
            del self._census_baselines[subscription_id]
        for subscription_id, reading in readings.items():
            if (
                subscription_id in self._census_judged
                or subscription_id not in self._census_directories
            ):
                # A census whose watcher does not hold the subscription's root
                # read none of its tree: the next census that reads it judges.
                continue
            baseline = self._census_baselines.get(subscription_id)
            if baseline is not None:
                owed = {
                    path: Change.modified if path in baseline else Change.added
                    for path, present in reading.items()
                    if baseline.get(path) != present
                }
            else:
                registered_ns = self._registered_ns.get(subscription_id)
                if registered_ns is None:
                    continue
                written_since = registered_ns - _REGISTRATION_SLACK_NS
                owed = {
                    path: Change.added
                    for path, present in reading.items()
                    if present.mtime_ns >= written_since
                }
            if self._installing:
                # The installation's last census is its baseline.
                self._install_owed[subscription_id] = owed
                continue
            self._census_judged.add(subscription_id)
            self._census_baselines.pop(subscription_id, None)
            self._census_owed_entries.update(owed)

    def _owed_census_changes(
        self, current: Mapping[tuple[str, str], _Present]
    ) -> set[tuple[str, str, Change]]:
        owed = {
            (*path, change)
            for path, change in self._census_owed_entries.items()
            if path in current and self._fired_readings.get(path) != current[path]
        }
        self._census_owed_entries.clear()
        return owed

    @staticmethod
    def _notification_changes(
        previous: Mapping[tuple[str, str], _Present],
        current: Mapping[tuple[str, str], _Present],
    ) -> set[tuple[str, str, Change]]:
        changes = {
            (*path, Change.modified if path in previous else Change.added)
            for path, reading in current.items()
            if previous.get(path) != reading
        }
        changes.update(
            (*path, Change.deleted) for path in previous.keys() - current.keys()
        )
        return changes

    async def aclose(self) -> None:
        """Stop this binding and wait until every owned task has exited."""

        self._closing = True
        if self._stop_watch is not None:
            self._stop_watch.set()
        cancel_scope = self._cancel_scope
        if cancel_scope is not None:
            cancel_scope.cancel()
        await self._closed.wait()

    async def _degrade(
        self, error: OSError | WatchfilesRustInternalError, path: Path | None
    ) -> None:
        """State a refused watch to this Context and retry it in the background.

        A filesystem watch is a kernel resource this Context asked for, not a
        precondition for opening a Context. When the resource is unavailable --
        `EMFILE` once the per-user inotify instance quota is spent, `ENOSPC`
        once its watch quota is, or the notifier reporting that its running
        watcher failed -- this one Context's file event sources are
        unavailable as a whole and it keeps everything else. The Context is
        told once per episode (`event.source_unavailable`), and the watch is
        retried with `SOURCE_RETRY_BACKOFF` until one starts, which tells the
        Context it is restored.
        """

        self._degraded = True
        self._watch_failures += 1
        delay = SOURCE_RETRY_BACKOFF.delay(self._watch_failures)
        logger.warning(
            "[event_source_binding] file event sources unavailable for this "
            "Context; retrying in {}s | context_id={} errno={} path={} reason={!r}",
            delay,
            self.context_id,
            error.errno if isinstance(error, OSError) else None,
            str(path),
            str(error),
        )
        if self._closing:
            return
        if self._unavailable_episode is None:
            self._unavailable_episode = uuid4().hex
            await self._state_file_source(
                SourceHandling.UNAVAILABLE,
                reason=f"the OS refused the file watch: {error}",
            )
        task_group = self._task_group
        if task_group is not None:
            task_group.start_soon(self._retry_watch, delay)

    async def _retry_watch(self, delay: float) -> None:
        """After `delay`, ask for the watch again from the current roots."""

        await anyio.sleep(delay)
        if self._closing:
            return
        self._degraded = False
        self._roots = frozenset()
        await self.reconcile_watches()

    async def _source_restored(self) -> None:
        """A watcher started: end an unavailability episode, if one is open."""

        self._watch_failures = 0
        if self._unavailable_episode is None:
            return
        await self._state_file_source(SourceHandling.RESTORED)
        self._unavailable_episode = None

    async def _state_file_source(
        self, handling: SourceHandling, *, reason: str = ""
    ) -> None:
        episode = self._unavailable_episode
        if episode is None:
            return
        try:
            await state_source_failure(
                self.runtime,
                context_id=self.context_id,
                source=SourceIdentity(kind=SourceKind.FILE_EVENTS),
                handling=handling,
                occurrence=episode,
                reason=reason,
            )
        except Exception as error:
            # The Context's writer is unavailable; its own fault is reported
            # by its supervisor, and the watch retry continues regardless.
            logger.opt(exception=error).warning(
                "[event_source_binding] file source fact not committed | "
                "context_id={} handling={}",
                self.context_id,
                handling.value,
            )

    async def run(self, *, task_status: TaskStatus[None]) -> None:
        """Own the nursery the watcher tasks live in for this Context's lifetime.

        The binding holds no watcher of its own until a subscription asks for
        one, so this parks rather than reading a queue. `stop` cancels this
        scope. The filesystem watcher blocks in the notify thread, and that
        thread returns before its timeout only after the stop event is set, so
        the event is set before this nursery waits for the watcher to leave.
        """

        with anyio.CancelScope() as cancel_scope:
            self._cancel_scope = cancel_scope
            try:
                async with anyio.create_task_group() as task_group:
                    self._task_group = task_group
                    if _KERNEL_NOTIFICATIONS:
                        self._kernel = _KernelWatches(self._entry_budget)
                        task_group.start_soon(self._follow_kernel, self._kernel)
                    task_group.start_soon(self._follow_settling)
                    task_status.started()
                    try:
                        await anyio.sleep_forever()
                    finally:
                        self._closing = True
                        stop_watch = self._stop_watch
                        if stop_watch is not None:
                            stop_watch.set()
            finally:
                if self._kernel is not None:
                    self._kernel.close()
                    self._kernel = None
                self._task_group = None
                self._stop_watch = None
                self._watch_stopped = None
                self._roots = frozenset()
                self._cancel_scope = None
                self._closed.set()

    async def _admit(self, batch: set[tuple[str, str, Change]]) -> None:
        """Match one coalesced batch against active subscriptions, once.

        The mechanism groups changes before waking this, so the Context state is
        read once for the batch rather than once per change.
        """

        notifications = tuple(
            _FileNotification(token, relative, _CHANGE_KINDS[change])
            for token, relative, change in sorted(
                batch, key=lambda item: (item[0], item[1])
            )
            if change in _CHANGE_KINDS
        )
        # The comparison runs first, so that by the time a notification is
        # matched every directory it could name has been read: a path the
        # comparison holds is left to it, and a path it does not hold -- its
        # directory is over the limit -- still fires from the notification.
        with self._file_sources.compilation_pass():
            await self.announce_compared_changes()
            if notifications:
                state = await self.runtime.current(self.context_id)
                await self._targets(state)
                self._agent_subscriptions(state)
                by_root = self._subscriptions_by_root(state.events.subscriptions)
                for notification in notifications:
                    await self._admit_one(by_root, notification)
                await self._settle()

    def _subscriptions_by_root(
        self, subscriptions: tuple[EventSubscriptionRecord, ...]
    ) -> Mapping[str, tuple[tuple[int, EventSubscriptionRecord], ...]]:
        """Group the active file subscriptions by the root they resolve against.

        Each keeps its position in Context state, so matches still submit in the
        order the subscriptions were registered.
        """

        by_root: dict[str, list[tuple[int, EventSubscriptionRecord]]] = {}
        for position, record in enumerate(subscriptions):
            key = _root_key(record)
            if key is None or self._is_runtime_instruction_watch(record):
                continue
            root = self._resolved_roots.get(record.subscription.subscription_id)
            if root is None:
                continue
            by_root.setdefault(root.token, []).append((position, record))
        return {root: tuple(records) for root, records in by_root.items()}

    async def _admit_one(
        self,
        by_root: Mapping[str, tuple[tuple[int, EventSubscriptionRecord], ...]],
        notification: _FileNotification,
    ) -> None:
        relative_path = notification.relative
        resolved = Path(relative_path)
        if resolved.is_absolute() or ".." in resolved.parts or "\x00" in relative_path:
            return
        matches: list[tuple[int, EventSubscriptionRecord, str]] = []
        for position, record in by_root.get(notification.source_token, ()):
            source = record.subscription.source
            if not isinstance(source, FileEventSource):
                continue
            if notification.change not in source.changes or not any(
                fnmatch(relative_path, pattern) for pattern in source.paths
            ):
                continue
            if self._is_compared(record, relative_path):
                continue
            matches.append((position, record, relative_path))
        # No deduplication map here: the mechanism coalesces duplicate
        # notifications for one change before this is woken, and a batch is a
        # set, so one change reaches one subscription once.
        for _, record, relative_path in sorted(matches, key=lambda match: match[0]):
            await self._offer(
                record,
                relative_path,
                notification.change,
                source_token=notification.source_token,
            )

    async def _offer(
        self,
        record: EventSubscriptionRecord,
        relative_path: str,
        change: FileChangeKind,
        *,
        source_token: str | None = None,
    ) -> None:
        """Fire a deletion now; hold a created or modified file until it settles.

        A file already waiting keeps its first kind, so a file created and
        then written again fires `created` once. A deletion ends its wait.
        Beyond `SETTLING_FILE_LIMIT` waiting files a change fires at once.
        """

        key = (record.subscription.subscription_id, relative_path)
        if change is FileChangeKind.DELETED:
            self._settling.pop(key, None)
            await self._submit(record, relative_path, change, source_token=source_token)
            return
        waiting = self._settling.get(key)
        if waiting is not None:
            waiting.record = record
            return
        if len(self._settling) >= SETTLING_FILE_LIMIT:
            if not self._settling_capped:
                self._settling_capped = True
                logger.warning(
                    "[event_source_binding] too many files waiting to settle; "
                    "further changes fire when seen | context_id={} limit={}",
                    self.context_id,
                    SETTLING_FILE_LIMIT,
                )
            await self._submit(record, relative_path, change, source_token=source_token)
            return
        self._settling[key] = _Settling(
            record=record,
            relative=relative_path,
            change=change,
            source_token=source_token,
            reading=None,
            since=self._clock(),
        )
        self._settling_wakeup.set()

    async def _settle(self) -> None:
        """Re-read every waiting file and fire each that has held still.

        A reading that differs from the last one restarts that file's window;
        a file that is gone, unreadable or no longer subscribed stops waiting.
        Every reading is taken, and every due file leaves the waiting set,
        before the first submission awaits, so one version fires once.
        """

        if self._closing:
            # A closing binding fires nothing more; nothing waits past it.
            self._settling.clear()
            return
        if not self._settling:
            return
        due: list[_Settling] = []
        async with self._comparison_lock:
            if self._closing:
                self._settling.clear()
                return
            state = await self.runtime.current(self.context_id)
            active = {
                record.subscription.subscription_id: record
                for record in state.events.subscriptions
                if _root_key(record) is not None
            }
            for key, waiting in tuple(self._settling.items()):
                record = active.get(key[0])
                current: _Present | None = None
                if record is not None:
                    async with self._file_sources.hold(state, record) as source:
                        if source is not None:
                            try:
                                observed = source.notification_observe(waiting.relative)
                            except (PermissionDeniedError, PermissionUnavailableError):
                                observed = None
                            except OSError as error:
                                if error.errno != errno.ELOOP:
                                    raise
                                observed = None
                            if observed is not None:
                                current = _Present(
                                    size=observed.size, mtime_ns=observed.mtime_ns
                                )
                if current is None:
                    del self._settling[key]
                    continue
                # Read after the entry, so a window never starts before the
                # reading that opened it.
                now = self._clock()
                if current != waiting.reading:
                    waiting.reading = current
                    waiting.since = now
                if now - waiting.since >= self._settle_seconds:
                    del self._settling[key]
                    due.append(waiting)
                    if waiting.source_token is not None:
                        if len(self._fired_readings) >= SETTLING_FILE_LIMIT:
                            self._fired_readings.clear()
                        self._fired_readings[
                            (waiting.source_token, waiting.relative)
                        ] = current
        for waiting in due:
            await self._submit(
                waiting.record,
                waiting.relative,
                waiting.change,
                source_token=waiting.source_token,
            )

    async def _follow_settling(self) -> None:
        """Re-read the waiting files when the earliest of them is due.

        The one timer a binding holds, and it sleeps without a deadline while
        no file is waiting. Every other trigger re-reads them as well.
        """

        while True:
            if not self._settling:
                self._settling_wakeup = anyio.Event()
                await self._settling_wakeup.wait()
                continue
            earliest = min(waiting.since for waiting in self._settling.values())
            await anyio.sleep(max(0.0, earliest + self._settle_seconds - self._clock()))
            with self._file_sources.compilation_pass():
                await self._settle()

    async def _submit(
        self,
        record: EventSubscriptionRecord,
        relative_path: str,
        change: FileChangeKind,
        *,
        source_token: str | None = None,
    ) -> None:
        state = await self.runtime.current(self.context_id)
        current = next(
            (
                candidate
                for candidate in state.events.subscriptions
                if candidate.subscription.subscription_id
                == record.subscription.subscription_id
            ),
            None,
        )
        if current is None or _root_key(current) is None:
            return
        async with self._file_sources.hold(state, current) as source:
            if source is None:
                return
            if (
                source_token is not None
                and source.notification_root.token != source_token
            ):
                return
            try:
                source.notification_observe(relative_path)
            except (PermissionDeniedError, PermissionUnavailableError):
                return
            except OSError as error:
                if error.errno == errno.ELOOP:
                    return
                raise
        subscription = current.subscription
        occurred_at = self.runtime.command_time()
        command_id = CommandId(
            derive_intent_digest(
                "file-event",
                str(self.context_id),
                str(subscription.subscription_id),
                relative_path,
                change.value,
                str(occurred_at),
            )
        )
        command = Command(
            command_id=command_id,
            name=RECORD_EXTERNAL_EVENT_FIRE,
            data=RecordExternalEventFire(
                subscription_id=SubscriptionId(str(subscription.subscription_id)),
                source=FileEventValue(
                    path=relative_path,
                    change=change,
                    occurred_at=occurred_at,
                ),
                event_message_id=derive_message_id(command_id, 0),
                instance_delivery_message_id=None,
                occurred_at=occurred_at,
            ),
        )
        await self.runtime.submit(
            self.context_id, command, deadline=self.runtime.new_deadline()
        )


class EventSourceBindingRuntime:
    """Own one watchdog observer per active Context and no filesystem poller."""

    def __init__(
        self,
        *,
        runtime: EventSourceBindingRuntimePort,
        declarations: DataPlaneDeclarationsPort,
        file_sources: FileWatchAuthority,
        settle_seconds: float = FILE_SETTLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runtime = runtime
        self._declarations = declarations
        self._file_sources = file_sources
        self._settle_seconds = settle_seconds
        self._clock = clock
        self._bindings: dict[ContextId, _Binding] = {}
        # Every Context's binding draws its entry notifications from this one
        # budget, so watches cannot spend the Host's open-file limit.
        self._entry_budget = _EntryBudget(entry_notification_budget())

    async def start(self, context_id: ContextId, task_group: TaskGroup) -> None:
        if context_id in self._bindings:
            raise RuntimeError(
                "EventSourceBindingRuntime.start: binding already exists; "
                f"context_id={context_id!r}"
            )
        binding = _Binding(
            context_id=context_id,
            runtime=self._runtime,
            declarations=self._declarations,
            entry_budget=self._entry_budget,
            file_sources=self._file_sources,
            settle_seconds=self._settle_seconds,
            clock=self._clock,
        )
        self._bindings[context_id] = binding
        await task_group.start(self._run, binding)

    async def reconcile(self, context_id: ContextId) -> None:
        binding = self._bindings.get(context_id)
        if binding is None:
            return
        # Default subscriptions, file watching and webhook targets reconcile
        # from the same trigger for the same reason: each makes the external
        # runtime match current state, and this edge already fires when that
        # state changes. Registering runs first so each Run's default watch
        # is in the set the watcher is then built over. File work runs only at
        # an advance that is a filesystem moment; every other advance is
        # bookkeeping that can neither change a watched file nor what is
        # watched.
        with self._file_sources.compilation_pass():
            if await binding.filesystem_moment():
                await binding.reconcile_default_subscriptions()
                await binding.reconcile_watches()
                await binding.reconcile_kernel_watches()
                await binding.announce_compared_changes()
        await self._reconcile_webhooks(context_id)

    async def _reconcile_webhooks(self, context_id: ContextId) -> None:
        state = await self._runtime.current(context_id)
        registered_endpoints = {
            str(endpoint.config.endpoint_id)
            for endpoint in self._runtime.webhook_state.endpoints
        }
        desired = {
            (
                source.endpoint_id,
                subscription.subscription.subscription_id,
            )
            for subscription in state.events.subscriptions
            if subscription.status.value == "active"
            and isinstance(
                (source := subscription.subscription.source),
                WebhookEventSource,
            )
            and source.endpoint_id in registered_endpoints
        }
        actual = {
            (
                str(endpoint.config.endpoint_id),
                str(target.subscription_id),
            )
            for endpoint in self._runtime.webhook_state.endpoints
            for target in endpoint.config.targets
            if target.context_id == context_id
        }
        for endpoint_id, subscription_id in sorted(desired - actual):
            await self._submit_webhook_target(
                AttachWebhookEventTarget(
                    endpoint_id=endpoint_id,
                    target=WebhookEventTarget(
                        context_id=context_id,
                        subscription_id=SubscriptionId(str(subscription_id)),
                    ),
                    message_id=MessageId(
                        f"event-webhook-attach:{context_id}:{subscription_id}"
                    ),
                    occurred_at=self._runtime.command_time(),
                ),
                attach=True,
            )
        for endpoint_id, subscription_id in sorted(actual - desired):
            await self._submit_webhook_target(
                DetachWebhookEventTarget(
                    endpoint_id=endpoint_id,
                    target=WebhookEventTarget(
                        context_id=context_id,
                        subscription_id=SubscriptionId(subscription_id),
                    ),
                    message_id=MessageId(
                        f"event-webhook-detach:{context_id}:{subscription_id}"
                    ),
                    occurred_at=self._runtime.command_time(),
                ),
                attach=False,
            )

    async def _submit_webhook_target(
        self,
        data: AttachWebhookEventTarget | DetachWebhookEventTarget,
        *,
        attach: bool,
    ) -> None:
        command_name = (
            ATTACH_WEBHOOK_EVENT_TARGET if attach else DETACH_WEBHOOK_EVENT_TARGET
        )
        await self._runtime.submit_instance(
            Command(
                command_id=CommandId(str(data.message_id)),
                name=command_name,
                data=data,
            )
        )

    async def stop(self, context_id: ContextId) -> None:
        binding = self._bindings.get(context_id)
        if binding is None:
            self._file_sources.close_context(context_id)
            await self._file_sources.settle_context(context_id)
            return
        await binding.aclose()
        if self._bindings.get(context_id) is binding:
            del self._bindings[context_id]
        self._file_sources.close_context(context_id)
        await self._file_sources.settle_context(context_id)

    async def close(self) -> None:
        for context_id in tuple(self._bindings):
            await self.stop(context_id)

    async def _run(
        self,
        binding: _Binding,
        *,
        task_status: TaskStatus[None],
    ) -> None:
        try:
            await binding.run(task_status=task_status)
        finally:
            if self._bindings.get(binding.context_id) is binding:
                del self._bindings[binding.context_id]
                self._file_sources.close_context(binding.context_id)
                await self._file_sources.settle_context(binding.context_id)


__all__ = [
    "FILE_SETTLE_SECONDS",
    "SETTLING_FILE_LIMIT",
    "DataPlaneDeclarationsPort",
    "EventSourceBindingRuntime",
    "EventSourceBindingRuntimePort",
]
