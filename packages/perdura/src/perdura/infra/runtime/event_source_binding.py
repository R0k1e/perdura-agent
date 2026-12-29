"""Event-driven external source bindings owned by active Context lifecycles."""

from __future__ import annotations

import errno
import os
import resource
import select
import sys
import tempfile
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, Set
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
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
from perdura.abi.execution.workdir import AGENT_INSTRUCTIONS_FILENAME
from perdura.abi.notice.message_name import MessageName
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    RecordExternalEventFire,
    RegisterEventSubscription,
    SubscriptionId,
    registered_subscription_id,
)
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.refused_inputs import RefusedInputKind, RefusedInputs
from perdura.app.source_retries import SourceRetries
from perdura.app.source_supervision import (
    state_source_failure,
)
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.file_event_questions import (
    FileEvents,
    RootKey,
    file_events,
    last_told,
    watched_root,
    webhook_subscriptions,
)
from perdura.infra.runtime.file_watch_authority import (
    AuthorizedFileWatchSource,
    FileWatchAuthority,
    FileWatchEntry,
    FileWatchListing,
    FileWatchObservation,
    FileWatchPage,
)
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.source_failure import (
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.events.subscription_reads import unavailable_file_events
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.lifecycle_commands import CONTEXT_REOPENED
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.instance.webhooks import (
    ATTACH_WEBHOOK_EVENT_TARGET,
    DETACH_WEBHOOK_EVENT_TARGET,
    AttachWebhookEventTarget,
    DetachWebhookEventTarget,
    InstanceWebhookState,
    WebhookEndpointRecord,
    WebhookEventTarget,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import MessageLogPage
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    OccurredAt,
    RunId,
)
from perdura.primitive.text import clip_cell
from watchfiles import Change, DefaultFilter
from watchfiles._rust_notify import WatchfilesRustInternalError


class EventSourceBindingRuntimePort(ContextReads, Protocol):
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


@dataclass(frozen=True)
class _Absent:
    """A path with nothing at it."""


@dataclass(frozen=True)
class _Present:
    """What a file entry looked like when it was last read."""

    size: int
    mtime_ns: int
    # When the entry last changed at all, a move into its directory included,
    # which keeps the modification time. It only dates a first reading: two
    # readings that differ in nothing else are the same content.
    ctime_ns: int = field(compare=False)


type _Observation = _Absent | _Present


def _reading(observed: FileWatchObservation) -> _Present:
    return _Present(
        size=observed.size, mtime_ns=observed.mtime_ns, ctime_ns=observed.ctime_ns
    )


def _observe(source: AuthorizedFileWatchSource, relative: str) -> _Observation:
    """Read one path's own entry, without descending into it."""

    observed = source.observe(relative)
    if observed is None:
        return _Absent()
    return _reading(observed)


# What one comparison of one directory may read. Listing and reading 1,000
# entries measured 2.4 ms on the machine this was decided on, 10,000 measured
# 20 ms and 100,000 measured 757 ms, and a comparison runs on the Context's own
# observer at every advance. A directory holding more than this is not
# compared: its patterns are matched against notifications, as every pattern
# was before patterns were compared at all.
COMPARED_DIRECTORY_ENTRY_LIMIT: Final = 1000

# How far before a registration, or a reopening from the archive, a file's time
# may lie and still count as after it. The time of either is read
# from the Host's clock and an entry's time is stamped by the kernel from its
# tick clock, which trails by up to one tick: 10 ms at the coarsest tick rate
# Linux ships. Two ticks of slack make the error an extra fire for an entry
# written in the 20 ms before it, never a missing one.
_REGISTRATION_SLACK_NS: Final = 20_000_000

# How long before the last comparison a file a wildcard reaches below its folder
# still counts as not told after a restart. The comparison does not read it: a
# notification reports it, which took up to 90 s on a loaded machine.
_NOTIFICATION_LAG_NS: Final = 300_000_000_000

# How often the census starts a directory's listing again because the directory
# was replaced between two of its pages, before it reads that directory as
# unreadable this time. A replacement is a change, so a notification follows.
_CENSUS_RESTARTS: Final = 3

# How many directories the kernel notifications acquire under one admission
# before they yield the event loop. Each is acquired by the full file policy,
# which measured a few milliseconds on the machine this was decided on, so the
# up to 512 a Host holds are acquired a page at a time.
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


def _file_time_ns() -> int:
    """Now, by the clock that stamps files, which can trail the Host's.

    Whatever changes from here on is stamped no earlier, so a file's time is
    compared with this one and needs no slack.
    """

    try:
        with tempfile.TemporaryFile() as stamped:
            return os.fstat(stamped.fileno()).st_ctime_ns
    except OSError:
        return time.time_ns() - _REGISTRATION_SLACK_NS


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


async def _observe_directory(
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
        listing = await source.list_directory(
            compared.directory, limit=COMPARED_DIRECTORY_ENTRY_LIMIT + 1
        )
    except (FileNotFoundError, NotADirectoryError):
        return entries
    if len(listing) > COMPARED_DIRECTORY_ENTRY_LIMIT:
        return _OverLimit()
    for entry in listing:
        if compared.names_entry(entry.name):
            entries[entry.name] = _reading(entry)
    return entries


@dataclass(frozen=True)
class _AgentTarget:
    """One active file subscription an Agent registered, and what it compares."""

    record: EventSubscriptionRecord
    key: RootKey
    directories: tuple[_ComparedDirectory, ...]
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
    belong to one frame guarded by the binding's census lock, which gives it up
    before the notifier is released.
    """

    roots: tuple[NativeNotificationRoot, ...]
    notifier: NativeNotifications
    watch_filter: DefaultFilter
    previous: dict[tuple[str, str], _Present]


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
    relative path. Kept for the next census: one of the same watcher reads again
    only what its scope names, while the same held source decides with the same
    inputs, and any keeps what it cannot read.
    """

    token: str
    decision_inputs: object
    readings: dict[tuple[str, str], _Present]
    directories: dict[str, set[str]]
    # What could not be read again since, whose earlier reading stands.
    unread: set[str] = field(default_factory=set)

    @property
    def listed(self) -> frozenset[str]:
        return frozenset(self.directories.keys() - self.unread)

    def copy(self) -> _TreeReading:
        return _TreeReading(
            self.token,
            self.decision_inputs,
            dict(self.readings),
            {directory: set(names) for directory, names in self.directories.items()},
            set(self.unread),
        )

    def forget(self, relative: str) -> None:
        """Forget everything read below `relative`, and that it was listed."""

        pending = [relative]
        while pending:
            directory = pending.pop()
            self.unread.discard(directory)
            listed = self.directories.pop(directory, None)
            if listed is None:
                continue
            for child in listed:
                self.readings.pop((self.token, child), None)
                pending.append(child)

    def keep(self, before: _TreeReading, relative: str) -> None:
        """Take over what was read of an entry that cannot be read now."""

        pending = [relative]
        while pending:
            path = pending.pop()
            if (reading := before.readings.get((self.token, path))) is not None:
                self.readings[(self.token, path)] = reading
            if (listed := before.directories.get(path)) is not None:
                self.directories[path] = set(listed)
                pending.extend(listed)
            self.unread.add(path)

    def relist(
        self,
        directory: str,
        entries: Iterable[FileWatchEntry],
        unread: Iterable[str],
        before: _TreeReading | None,
    ) -> list[str]:
        """Take a directory's fresh listing; the directories to list next.

        Those are the directories it holds that are not listed yet, and those
        whose own entry changed, which a change to their listing does. For an
        entry that is `unread`, what `before` read of it stands.
        """

        previous = self.directories.get(directory, set())
        listed: set[str] = set()
        unlisted: list[str] = []
        for entry in entries:
            child = f"{directory}/{entry.name}" if directory else entry.name
            listed.add(child)
            reading = _reading(entry)
            earlier = self.readings.get((self.token, child))
            self.readings[(self.token, child)] = reading
            if entry.is_directory and not entry.is_symlink:
                if child not in self.listed or earlier != reading:
                    unlisted.append(child)
            else:
                self.forget(child)
        for name in unread:
            child = f"{directory}/{name}" if directory else name
            if before is not None and (self.token, child) in before.readings:
                listed.add(child)
                self.keep(before, child)
        for child in previous - listed:
            self.readings.pop((self.token, child), None)
            self.forget(child)
        self.directories[directory] = listed
        self.unread.discard(directory)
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
        listings = set(self.unread)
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


@dataclass(frozen=True)
class _FileNotification:
    source_token: str
    relative: str
    change: FileChangeKind


# What a Context log advance must differ in for a filesystem change to have
# had a moment to originate, or for what is watched to differ: how many of the
# Context's CodeRuns have settled (Agent code ran), the active subscriptions (a
# registration or withdrawal), and the current file policy of the Context and
# its ancestors (any grant, rule or goal epoch). `None` for a Context with
# nothing to watch.
type _FilesystemMoment = tuple[int, frozenset[SubscriptionId], CurrentFilePolicy | None]


# The facts a file source's root depends on: which root it names and the
# directory it names instead of a root. None changes for a
# subscription's lifetime, so a root resolved once for this key is the root for
# every later advance.
class _Binding:
    def __init__(
        self,
        *,
        context_id: ContextId,
        runtime: EventSourceBindingRuntimePort,
        entry_budget: _EntryBudget,
        file_sources: FileWatchAuthority,
        settle_seconds: float,
        clock: Callable[[], float],
        opened_ns: int,
        refused_inputs: RefusedInputs | None,
    ) -> None:
        self.context_id = context_id
        self._refused_inputs = refused_inputs
        # Every file changed before these times was read and told, one a
        # comparison reads and one only a census does: by the binding before
        # this one, whose Host may have been killed. Without its record both
        # are the Host's opening. `_store_read` moves the stored times on.
        self._read_path = (
            context_store_root(file_sources.directories.instance_root, context_id)
            / "runtime-state"
            / "files-read"
        )
        try:
            compared, census = self._read_path.read_text(encoding="ascii").split()
            self._read_ns = (int(compared), int(census))
        except (OSError, ValueError):
            self._read_ns = (opened_ns, opened_ns)
        # The times to store next, how many readings have changes not told
        # yet, and whether telling one failed, after which nothing is stored.
        self._read_next_ns = self._read_ns
        self._read_stored = False
        self._telling_depth = 0
        self._telling_failed = False
        self._reopened_ns = 0
        self.runtime = runtime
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
        # What the last census read, by subscription, for the next to start from.
        self._census_trees: dict[SubscriptionId, _TreeReading] = {}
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
        self._cancel_scope: anyio.CancelScope | None = None
        self._task_group: TaskGroup | None = None
        self._roots: frozenset[NativeNotificationRoot] = frozenset()
        self._stop_watch: anyio.Event | None = None
        self._watch_stopped: anyio.Event | None = None
        self._closed = anyio.Event()
        self._closing = False
        self._degraded = False
        # When a failed watch is tried again and when the Context is told.
        self._watch_retries = SourceRetries()
        # The kernel notifications over compared directories and their
        # entries, while `run` holds them; `None` on a platform without kqueue.
        self._kernel: _KernelWatches | None = None
        # Resolved roots of keys whose directory existed when first asked.
        self._resolved_roots: dict[SubscriptionId, NativeNotificationRoot] = {}
        # The active file subscriptions Agents registered, by id, with the
        # subscription records they were derived from. Run identity is
        # provenance: an Agent subscription remains active after its Run ends.
        self._agent_targets: Mapping[SubscriptionId, _AgentTarget] = {}
        self._agent_targets_seen: tuple[EventSubscriptionRecord, ...] | None = None
        # The last place a subscription had taken at the previous derivation, or
        # `None` before the first: one that is there when the binding first looks
        # may have been owed a fire while no binding was looking, if it has not
        # fired yet.
        self._last_place: int | None = None
        # The active ones the first look found, which a change not told yet is
        # owed to, those of them that had fired, and whether the fires and the
        # last reopening, before which an archived Context watched nothing, were
        # read.
        self._found_active: frozenset[SubscriptionId] = frozenset()
        self._found_fired: frozenset[SubscriptionId] = frozenset()
        self._history_read = False
        # When each subscription whose first reading is judged against its
        # registration was registered.
        self._registered_ns: dict[SubscriptionId, int] = {}
        # Those first seen since the last comparison, which has yet to judge them.
        self._not_compared: set[SubscriptionId] = set()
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
        # it started is still owed: a watcher with no nursery yet or a
        # subscription whose root is not there.
        self._moment: _FilesystemMoment | None = None
        self._reconcile_owed = False
        # The watches that could not be read at the last look, the retries of
        # each, those the log says the Agent believes unavailable, and whether
        # another attempt is on its way.
        self._unread: Mapping[SubscriptionId, OSError] = {}
        self._unread_retries: defaultdict[str, SourceRetries] = defaultdict(
            SourceRetries
        )
        self._told_unavailable: frozenset[str] = frozenset()
        self._retry_owed = False

    async def _desired_roots(self) -> frozenset[NativeNotificationRoot]:
        """The roots this Context's active file Events asked about.

        Each source names the root its patterns resolve against, and the same
        resolver answers here and in the filter, so a watched root and a
        matched root cannot disagree. Deriving the key set from current state
        keeps a root whose subscription is gone from surviving in an
        accumulated set. Agent Events are Context-owned and keep their roots
        after the registering Run settles.
        """

        events = await self.runtime.read(self.context_id, file_events)
        candidates = {
            record.subscription.subscription_id: record for record in events.active
        }
        active_ids = frozenset(
            record.subscription.subscription_id for record in candidates.values()
        )
        for subscription_id in self._source_subscription_ids - active_ids:
            self._file_sources.release(self.context_id, subscription_id)
            self._unread_retries.pop(str(subscription_id), None)
            self._file_sources.set_heard(
                self.context_id, str(subscription_id), heard=True
            )
        self._source_subscription_ids = active_ids
        self._told_unavailable = events.told_unavailable
        resolved: dict[SubscriptionId, NativeNotificationRoot] = {}
        async with self._file_sources.hold_many(
            events.now, tuple(candidates.values())
        ) as held:
            for subscription_id, source in held.items():
                # Equal directory spellings do not make two separately
                # acquired subscription sources the same lifetime lease.
                resolved[subscription_id] = source.notification_root
            self._unread = held.unread
        self._resolved_roots = resolved
        if len(resolved) < len(candidates):
            # A root not there yet, or not acquirable now, is asked for again
            # at the next advance, as every root was before advances were
            # told apart.
            self._reconcile_owed = True
        return frozenset(resolved.values())

    async def filesystem_moment(self) -> bool:
        """Whether this advance is a moment a watched file can have changed at.

        A CodeRun settling after Agent code ran, a file subscription
        registered or withdrawn, and a change of the file policy of this
        Context or an ancestor are such moments; the
        bookkeeping advances between them are not, and reconcile nothing.
        Notifications and watcher starts run the comparison themselves. Work a
        previous moment started and could not finish -- a watcher with no
        nursery yet or a subscription whose root does not exist yet -- is retried at every advance until it is
        done, as before.
        """

        events = await self.runtime.read(self.context_id, file_events)
        active = frozenset(
            record.subscription.subscription_id for record in events.active
        )
        policy: CurrentFilePolicy | None = None
        if active:
            try:
                policy = await self._file_sources.current_policy(events.now)
            except ContextCommandRefused:
                # A lineage that cannot be read now is not a settled moment;
                # the full reconcile reports it as it always has.
                self._moment = None
                return True
        moment: _FilesystemMoment = (
            events.last_settled if active else 0,
            active,
            policy,
        )
        if moment == self._moment and not self._reconcile_owed:
            return False
        self._moment = moment
        self._reconcile_owed = False
        return True

    def _agent_subscriptions(
        self, events: FileEvents
    ) -> Mapping[SubscriptionId, _AgentTarget]:
        """The Agent's active file Events, re-derived on a change.

        A watch lasts for the Context, even after the code that registered it settles.
        """

        if self._agent_targets_seen == events.active:
            return self._agent_targets
        self._agent_targets_seen = events.active
        targets: dict[SubscriptionId, _AgentTarget] = {}
        for record in events.active:
            key = watched_root(record)
            source = record.subscription.source
            if key is None or not isinstance(source, FileEventSource):
                continue
            subscription_id = record.subscription.subscription_id
            targets[subscription_id] = _AgentTarget(
                record=record,
                key=key,
                directories=_compared_directories(source),
                changes=frozenset(source.changes),
            )
            if (
                self._last_place is None
                or events.places[subscription_id] > self._last_place
            ) and subscription_id not in self._registered_ns:
                self._not_compared.add(subscription_id)
                # The fires of one found fired say what it is owed.
                if self._last_place is not None or not record.fire_count:
                    self._registered_ns[subscription_id] = int(
                        float(record.registered_at) * 1_000_000_000
                    )
        if self._last_place is None:
            self._found_active = frozenset(targets)
            self._found_fired = frozenset(
                subscription_id
                for subscription_id, target in targets.items()
                if target.record.fire_count
            )
        # One that ends here and comes back has been looked at.
        self._found_active &= targets.keys()
        self._last_place = events.last_place
        for slot in tuple(self._directories_observed):
            if slot[0] not in targets:
                del self._directories_observed[slot]
        self._not_compared &= targets.keys()
        self._agent_targets = targets
        return targets

    async def _read_history(self) -> None:
        """Read when the Context was last reopened.

        What was written while it was archived is not owed.
        """

        after = LogPosition(0)
        while page := await self.runtime.read_by_name(
            self.context_id, CONTEXT_REOPENED, after=after, limit=256
        ):
            after, _, message = page[-1]
            self._reopened_ns = int(float(message.meta.at) * 1_000_000_000)
        self._history_read = True

    async def _owed_at_first_reading(
        self,
        subscription_id: SubscriptionId,
        entries: Mapping[str, _Present],
        read_ns: int,
    ) -> Mapping[str, Change]:
        """How the entries of a first reading changed; a baseline has none.

        A path told before is told again only for content written since. One
        reading cannot tell another path's creation from its modification.
        """

        registered_ns = self._registered_ns.get(subscription_id)
        found = subscription_id in self._found_active
        if registered_ns is None and not found:
            return {}
        fired = subscription_id in self._found_fired
        since_ns = max(read_ns, self._reopened_ns - _REGISTRATION_SLACK_NS)
        if registered_ns is not None:
            registered_ns -= _REGISTRATION_SLACK_NS
            since_ns = max(since_ns, registered_ns)

        untold = {
            path
            for path, entry in entries.items()
            if (
                registered_ns is not None
                and not fired
                and entry.mtime_ns >= registered_ns
            )
            or entry.ctime_ns >= since_ns
        }
        if not found:
            return dict.fromkeys(untold, Change.added)
        target = self._agent_targets.get(subscription_id)
        if target is None:
            # It ended while its files were read.
            return {}
        # Nothing was told before the registration, so what is older is owed
        # only by the rule above.
        earliest = int(float(target.record.registered_at) * 1_000_000_000)
        told = await self.runtime.read(
            self.context_id,
            partial(
                last_told,
                subscription_id=subscription_id,
                paths=tuple(
                    path
                    for path, entry in entries.items()
                    if path in untold or entry.mtime_ns > earliest
                ),
            ),
        )
        return {
            path: Change.modified if path in told else Change.added
            for path, entry in entries.items()
            if (entry.mtime_ns > told[path] if path in told else path in untold)
        }

    @contextmanager
    def _telling(self) -> Iterator[None]:
        """Hold back the stored time while changes read here are not yet told."""

        self._telling_depth += 1
        try:
            yield
        except BaseException:
            self._telling_failed = True
            raise
        finally:
            self._telling_depth -= 1
        self._store_read()

    def _store_read(self) -> None:
        """Store up to when this Context's files were read and told.

        A Host that dies leaves this time, and the next one owes every file
        that changed after it and that the log does not show as told. A time
        that is too old costs nothing but that comparison, so whatever is still
        on its way keeps the old one: a file that settles, a census entry not
        matched yet, a wildcard whose folders no census has read.
        """

        if (
            self._closing
            or self._telling_depth
            or self._telling_failed
            or self._settling
            or self._installing
            or self._census_owed_entries
            or self._not_compared
            or self._unread_listings()
            or any(
                subscription_id not in self._census_judged
                and isinstance(
                    source := target.record.subscription.source, FileEventSource
                )
                and _literal_prefixes(source)
                for subscription_id, target in self._agent_targets.items()
            )
        ):
            return
        self._write_read(self._read_next_ns)

    def _write_read(self, read_ns: tuple[int, int]) -> None:
        if not self._agent_targets:
            return
        written = self._read_path.with_suffix(".new")
        try:
            # A late census may finish after the Context store has gone away.
            # The watcher owns runtime-state, never its ancestors.
            self._read_path.parent.mkdir(exist_ok=True)
            written.write_text("{} {}".format(*read_ns), encoding="ascii")
            written.replace(self._read_path)
        except OSError as error:
            logger.warning(
                "[event_source_binding] could not store when files were read | "
                "context_id={} reason={!r}",
                self.context_id,
                str(error),
            )
            return
        self._read_stored = True

    async def _agent_changes(
        self, events: FileEvents
    ) -> list[tuple[EventSubscriptionRecord, str, FileChangeKind]]:
        """Compare every directory an Agent's patterns name with its last reading.

        A directory read for the first time is the baseline, except for a
        subscription registered under this binding or found unfired when the
        binding first looked, as after a Host restart: an entry written since
        its registration is a change the subscription was already owed. So is,
        for every subscription the binding found, an entry that changed since
        the Host opened: its API can answer long before this first look. That
        reading cannot tell a creation from a modification, so it reports
        `created` unless the subscription asks only for `modified`. What
        changed before the Host opened is the baseline of a subscription found
        already fired, so a restart alone never fires it again. A directory
        over the limit, or back under it, is taken as it stands.
        """

        fires: list[tuple[EventSubscriptionRecord, str, FileChangeKind]] = []
        for subscription_id, target in self._agent_subscriptions(events).items():
            self._not_compared.discard(subscription_id)
            for compared in target.directories:
                slot = (subscription_id, compared.directory)
                previous = self._directories_observed.get(slot)
                async with self._hold(events.now, target.record) as source:
                    if source is None:
                        continue
                    current = await _observe_directory(source, compared)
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
                    owed = await self._owed_at_first_reading(
                        subscription_id,
                        {f"{prefix}{name}": entry for name, entry in current.items()},
                        self._read_ns[0],
                    )
                    changed = [
                        (
                            name,
                            FileChangeKind.CREATED
                            if change is Change.added
                            and FileChangeKind.CREATED in target.changes
                            else FileChangeKind.MODIFIED,
                        )
                        for name in sorted(current)
                        if (change := owed.get(f"{prefix}{name}")) is not None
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
        says nothing -- so for a pattern that names one directory's own
        entries, the comparison is what fires
        and a notification is only one of the moments that run it. Every
        observation is recorded before the first submission awaits, so a
        trigger that runs meanwhile finds the change already taken and one
        change fires once. This is the one comparison: a further moment to
        run it is one more call of this.
        """

        if self._closing:
            return
        with self._file_sources.compilation_pass(), self._telling():
            await self._announce_compared_changes()

    async def _announce_compared_changes(self) -> None:
        async with self._comparison_lock:
            if self._closing:
                return
            events = await self.runtime.read(self.context_id, file_events)
            self._agent_subscriptions(events)
            if self._agent_targets and not self._read_stored:
                self._write_read(self._read_ns)
            if self._found_active and not self._history_read:
                await self._read_history()
                if self._closing:
                    return
                events = await self.runtime.read(self.context_id, file_events)
            read_ns = _file_time_ns()
            observed = dict(self._directories_observed)
            try:
                fires = await self._agent_changes(events)
                rearmed = await self._rewatch_kernel()
            except OSError:
                # The next comparison finds the changes this one cannot tell.
                self._directories_observed = observed
                raise
        for record, relative_path, change in fires:
            await self._offer(record, relative_path, change)
        # A notification may still be on its way for what only a census reads.
        compared, census = self._read_next_ns
        self._read_next_ns = (
            max(compared, read_ns),
            max(census, read_ns - _NOTIFICATION_LAG_NS),
        )
        if rearmed:
            await self.announce_compared_changes()
        if self._census_owed and self._census_frame is not None:
            # A census holds the census lock, and this may run inside one: the
            # owed census is a task of its own that waits for the lock.
            scope = self._take_owed_census()
            if self._task_group is not None:
                self._task_group.start_soon(self._census_if_running, scope)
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
            unread = self._unread
            desired = await self._desired_roots()
        await self._tell_unread()
        # What changed while a watch could not be read is found by a new first
        # census: the notifications of it are spent.
        if desired == self._roots and not unread.keys() - self._unread.keys():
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
            self._agent_subscriptions(
                await self.runtime.read(self.context_id, file_events)
            )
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
        events = await self.runtime.read(self.context_id, file_events)
        self._agent_subscriptions(events)
        with ExitStack() as release:
            for target in self._agent_targets.values():
                async with self._hold(events.now, target.record) as source:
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
                    async with self._hold(events.now, target.record) as source:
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
                async with self._hold(events.now, target.record) as source:
                    if source is None:
                        continue
                    root = Path(source.notification_root.token)
                    for compared in target.directories:
                        directory = root / compared.directory
                        reading = self._directories_observed.get(
                            (subscription_id, compared.directory)
                        )
                        if (
                            directory not in directories
                            or FileChangeKind.MODIFIED not in target.changes
                            or isinstance(reading, _OverLimit)
                            or not reading
                        ):
                            continue
                        try:
                            opened_entries = await source.duplicate_entries(
                                compared.directory,
                                reading,
                                limit=max(
                                    0, capacity - len(subdirectories) - len(entries)
                                ),
                                release=release,
                            )
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                        entries.update(
                            (directory / name, descriptor)
                            for name, descriptor in opened_entries.items()
                        )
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
            changed = ready & self._census_paths
            if changed and await self._census_if_running(
                _CensusScope(frozenset(map(_census_location, changed)))
            ):
                continue
            async with self.degrading():
                await self.announce_compared_changes()

    async def _census_if_running(self, scope: _CensusScope | None) -> bool:
        """Take the census owed by a kernel notification or a refused listing.

        A directory below a wildcard pattern's literal prefix changed, and a
        file written into it, or a directory made in it, is matched only from
        what the census reads: the census lists the directories `scope` names
        again, or reads the whole tree for `None`. A watcher that is starting
        may have read the directory before the change, so this waits until it
        runs. Returns whether a running watcher took it: the first census of the
        next one finds the change otherwise. The census runs the comparison
        too, as every hint does.
        """

        async with self._census_lock:
            frame = self._census_frame
            if frame is None:
                return False
            try:
                await self._follow_hints(frame, (), scope)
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
                        with self._telling():
                            if owed:
                                await self._admit(owed)
                            self._census_owed_entries.clear()
                            await self._settle()
                    await self._source_restored()
                    async with anyio.create_task_group() as group:
                        group.start_soon(stop_notifications, group)
                        try:
                            while True:
                                hints = await notifier.receive()
                                async with self._census_lock:
                                    await self._follow_hints(
                                        frame, hints, _hint_scope(hints)
                                    )
                        except OSError as error:
                            await self._degrade(error, roots[0].host_path)
                            group.cancel_scope.cancel()
                finally:
                    # No kernel notification may census through a notifier that
                    # is about to close: wait out one that is running.
                    with anyio.CancelScope(shield=True):
                        async with self._census_lock:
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
            # A start that failed judged nothing: the next one judges afresh.
            for subscription_id, owed in self._install_owed.items():
                self._census_judged.add(subscription_id)
                self._census_baselines.pop(subscription_id, None)
                self._census_owed_entries.update(owed)
        finally:
            self._installing = False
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

    async def _follow_hints(
        self,
        frame: _CensusFrame,
        hints: tuple[NativeNotificationHint, ...],
        scope: _CensusScope | None,
    ) -> None:
        """Census, compare and match one batch of hints in one derivation pass.

        The census reads again what `scope` names, or the whole tree for
        `None`. The census, the comparison and the matching share one pass, so
        a notification derives each watch profile once; the next notification
        derives afresh. A hint in a folder this census could not read tells
        nothing: the next census that can read it finds the change. The frame
        takes the census once every change it found waits to be told: until then
        a failure leaves them to the next census.
        """

        with self._file_sources.compilation_pass(), self._telling():
            previous = frame.previous
            current = await self._notification_census(
                frame.roots, frame.notifier, scope
            )
            batch = self._notification_changes(previous, current)
            # An owed entry that also changed since the last census is in the
            # batch already, as that change.
            batch.update(
                (token, relative, change)
                for token, relative, change in self._owed_census_changes(current)
                if previous.get((token, relative)) == current.get((token, relative))
            )
            changed = {(token, relative) for token, relative, _ in batch}
            raw: dict[tuple[str, str], Change] = {}
            for hint in hints:
                if (
                    hint.source_token is not None
                    and hint.relative is not None
                    and hint.change is not None
                    and not self._kept_reading(hint.source_token, hint.relative)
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
                if frame.watch_filter(change, relative)
            }
            if filtered:
                await self._admit(filtered)
            else:
                await self.announce_compared_changes()
            frame.previous = current
            self._census_owed_entries.clear()
            await self._settle()
        if await self._rewatch_after_census():
            await self._follow_hints(frame, (), self._take_owed_census())

    def _kept_reading(self, token: str, relative: str) -> bool:
        """Whether the last census kept an earlier reading of this path's folder."""

        folders = {"", *_ancestors(relative)}
        read = [
            subscription_id not in self._unread and tree.unread.isdisjoint(folders)
            for subscription_id, tree in self._census_trees.items()
            if tree.token == token
        ]
        return bool(read) and not any(read)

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
        events = await self.runtime.read(self.context_id, file_events)
        records = {
            record.subscription.subscription_id: record for record in events.active
        }
        kept = self._census_trees
        trees: dict[SubscriptionId, _TreeReading] = {}
        # Each directory is read under acquisitions of its own, one page each.
        work: deque[tuple[SubscriptionId, str, bool]] = deque()
        async with self._file_sources.hold_many(
            events.now, tuple(records.values())
        ) as held:
            self._note_unread(held.unread)
            for subscription_id in records:
                if subscription_id in held.unread and subscription_id in kept:
                    trees[subscription_id] = kept[subscription_id].copy()
                    continue
                source = held.get(subscription_id)
                if source is None or source.notification_root not in roots:
                    continue
                token = source.notification_root.token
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
            before = kept.get(subscription_id)
            if before is not None and before.token != tree.token:
                before = None
            try:
                listing = await self._census_listing(
                    events.now,
                    records[subscription_id],
                    roots,
                    notifier,
                    tree,
                    directory,
                    observe_itself=observe_itself,
                )
            except (PermissionError, BlockingIOError):
                if before is not None:
                    tree.keep(before, directory)
                else:
                    tree.unread.add(directory)
                continue
            if listing is None:
                tree.forget(directory)
                continue
            work.extend(
                (subscription_id, child, False)
                for child in tree.relist(directory, *listing, before)
            )
        await checkpoint()
        observed: dict[tuple[str, str], _Present] = {}
        watched: set[tuple[str, str]] = set()
        kept_next: dict[SubscriptionId, _TreeReading] = {}
        async with self._file_sources.hold_many(
            events.now, tuple(records.values())
        ) as held:
            self._note_unread(held.unread)
            for subscription_id in held.unread.keys() & trees.keys():
                before = kept.get(subscription_id, trees[subscription_id])
                observed.update(before.readings)
                watched.update((before.token, listed) for listed in before.listed)
                kept_next[subscription_id] = trees[subscription_id] = before
            for subscription_id, source in held.items():
                if source.notification_root not in roots:
                    continue
                tree = trees.get(subscription_id)
                if tree is not None:
                    observed.update(tree.readings)
                    watched.update((tree.token, listed) for listed in tree.listed)
                    if source.decision_inputs == tree.decision_inputs:
                        kept_next[subscription_id] = tree
        notifier.retain_directories(frozenset(watched))
        self._census_trees = kept_next
        if self._unread_listings() and not self._retry_owed:
            self._retry_after(self._watch_retries.failed())
        directories = {
            subscription_id: tree.listed
            for subscription_id, tree in trees.items()
            if tree.directories
        }
        self._census_directories = directories
        await self._judge_first_census(records.keys(), trees)
        return observed

    async def _census_listing(
        self,
        now: ContextNow,
        record: EventSubscriptionRecord,
        roots: tuple[NativeNotificationRoot, ...],
        notifier: NativeNotifications,
        tree: _TreeReading,
        directory: str,
        *,
        observe_itself: bool,
    ) -> tuple[list[FileWatchEntry], list[str]] | None:
        """One directory's authorized entries and unread names, page by page.

        Every page acquires the subscription's source afresh and is bracketed
        by the directory's acquisition, and the loop is yielded between pages,
        never with authority held. A page that fails discards the directory's
        whole listing, as a directory replaced between pages restarts it.
        With `observe_itself`, the directory's own entry is read again too, as
        its parent's listing would. `None` when the directory is gone. One that
        may not be read is a `PermissionError`, and one that keeps changing a
        `BlockingIOError`: neither says anything of the files below it.
        """

        entries: list[FileWatchEntry] = []
        unread: list[str] = []
        rest: FileWatchListing | None = None
        restarts = 0
        while True:
            async with self._hold(now, record) as source:
                if (
                    source is None
                    and record.subscription.subscription_id in self._unread
                ):
                    raise PermissionError("The watch cannot be read now")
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
                            itself = source.notification_observe(directory)
                            if itself is None:
                                tree.readings.pop(key, None)
                            else:
                                tree.readings[key] = _reading(itself)
                        page = await source.notification_page(
                            directory,
                            watch_directory=partial(
                                notifier.watch_directory, tree.token, directory
                            ),
                        )
                    else:
                        page = await source.notification_page_after(rest)
                except OSError as error:
                    if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        return None
                    raise
            if page is None:
                restarts += 1
                if restarts > _CENSUS_RESTARTS:
                    raise BlockingIOError("The watched folder kept changing")
                entries.clear()
                unread.clear()
                rest = None
            else:
                entries.extend(page.entries)
                unread.extend(page.unread)
                rest = page.rest
                if rest is None:
                    return entries, unread
            # Never retain current authority across this cooperative yield.
            await checkpoint()

    @asynccontextmanager
    async def _hold(
        self, now: ContextNow, record: EventSubscriptionRecord
    ) -> AsyncIterator[AuthorizedFileWatchSource | None]:
        """Its source, `None` also for one that cannot be read, now `_unread`."""

        if record.subscription.subscription_id in self._unread:
            yield None
            return
        async with self._file_sources.hold_many(now, (record,)) as held:
            self._note_unread(held.unread)
            yield held.get(record.subscription.subscription_id)

    def _note_unread(self, unread: Mapping[SubscriptionId, OSError]) -> None:
        """Look again soon at a watch that cannot be read since the last look."""

        if unread.keys() - self._unread.keys():
            self._unread = {**self._unread, **unread}
            if not self._retry_owed:
                self._retry_after(0.0)

    async def _judge_first_census(
        self,
        active: Set[SubscriptionId],
        trees: Mapping[SubscriptionId, _TreeReading],
    ) -> None:
        """Owe a subscription what changed before its census could see it.

        A busy Host can arm a watch after its Agent has parked, and a census
        reads what is there as the baseline no notification reports. As in the
        comparison, a subscription registered under this binding, or found
        unfired when it first looked, is owed every entry written since its
        registration, and each one found then is owed what changed since the
        Host opened. A watcher is
        replaced whenever its roots change, as when a parked Run's own roots
        drop, and a subscription the replaced watcher read is owed every entry
        that differs from its last census.
        """

        for subscription_id in self._census_baselines.keys() - active:
            # The subscription ended before a census read it again.
            del self._census_baselines[subscription_id]
        for subscription_id, tree in trees.items():
            reading = tree.readings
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
                } | {
                    path: Change.deleted
                    for path in baseline.keys() - reading.keys()
                    if path[0] == tree.token
                }
            else:
                changes = await self._owed_at_first_reading(
                    subscription_id,
                    {path: present for (_token, path), present in reading.items()},
                    self._read_ns[1],
                )
                owed = {
                    entry: changes[entry[1]] for entry in reading if entry[1] in changes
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
        return {
            (*path, change)
            for path, change in self._census_owed_entries.items()
            if (path in current) is (change is not Change.deleted)
        }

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

    def _stop_watching(self) -> None:
        if not self._closing and self._last_place is not None:
            # A binding that ends in order waits for no notification.
            self._read_next_ns = (self._read_next_ns[0], _file_time_ns())
            self._store_read()
        self._closing = True

    async def aclose(self) -> None:
        """Stop this binding and wait until every owned task has exited."""

        self._stop_watching()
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
        unavailable as a whole and it keeps everything else. The watch is
        retried with `SourceRetries` until one starts. A Context that was told
        of the outage, because it lasted, is told that it is restored.
        """

        self._degraded = True
        if not self._retry_owed:
            self._retry_after(await self._tell(self._watch_retries, "", error, path))

    @asynccontextmanager
    async def degrading(self) -> AsyncIterator[None]:
        """Handle a failed read of what is watched like a refused watch."""

        try:
            yield
        except OSError as error:
            await self._degrade(error, None)

    async def _tell_unread(self) -> None:
        """Tell which watches cannot be read, and which of those can be again."""

        for name in {
            str(watch) for watch in self._source_subscription_ids - self._unread.keys()
        } & (self._told_unavailable | self._file_sources.unheard(self.context_id)):
            await self._restored(self._unread_retries[name], name)
        if self._unread and not self._retry_owed:
            self._retry_after(
                min(
                    [
                        await self._tell(
                            self._unread_retries[str(watch)], str(watch), error, None
                        )
                        for watch, error in self._unread.items()
                    ]
                )
            )

    async def _tell(
        self,
        retries: SourceRetries,
        name: str,
        error: OSError | WatchfilesRustInternalError,
        path: Path | None,
    ) -> float:
        """Tell this Context of an outage that lasts; the wait before a retry."""

        delay = retries.failed()
        self._file_sources.set_heard(self.context_id, name, heard=False)
        logger.warning(
            "[event_source_binding] file event sources unavailable for this "
            "Context; retrying in {}s | context_id={} errno={} path={} reason={!r}",
            delay,
            self.context_id,
            error.errno if isinstance(error, OSError) else None,
            str(path),
            str(error),
        )
        if retries.lasting and not self._closing:
            await self._state_file_source(
                name,
                SourceHandling.UNAVAILABLE,
                reason=f"files could not be watched: {error}",
            )
        return delay

    def _retry_after(self, delay: float) -> None:
        task_group = self._task_group
        if task_group is not None and not self._closing:
            self._retry_owed = True
            task_group.start_soon(self._retry_watch, delay)

    def _unread_listings(self) -> bool:
        return any(tree.unread for tree in self._census_trees.values())

    async def _retry_watch(self, delay: float) -> None:
        """After `delay`, ask for the watch again from the current roots."""

        await anyio.sleep(delay)
        self._retry_owed = False
        if self._closing:
            return
        if self._degraded:
            self._degraded = False
            self._roots = frozenset()
        async with self.degrading():
            await self.reconcile_watches()
            if self._unread_listings():
                await self._census_if_running(_CensusScope())

    async def _source_restored(self) -> None:
        """A watcher started: end what the Agent was told of its absence."""

        await self._restored(self._watch_retries, "")

    async def _restored(self, retries: SourceRetries, name: str) -> None:
        retries.started()
        self._file_sources.set_heard(self.context_id, name, heard=True)
        await self._state_file_source(name, SourceHandling.RESTORED)

    async def _state_file_source(
        self, name: str, handling: SourceHandling, *, reason: str = ""
    ) -> None:
        """Tell the Context, unless its rows say that it knows, also from an earlier Host."""

        try:
            told = await self.runtime.read(self.context_id, unavailable_file_events)
            if (name in told) is (handling is SourceHandling.UNAVAILABLE):
                return
            await state_source_failure(
                self.runtime,
                context_id=self.context_id,
                source=SourceIdentity(kind=SourceKind.FILE_EVENTS, name=name),
                handling=handling,
                occurrence=uuid4().hex,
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
                        self._stop_watching()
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
        """Offer one coalesced batch to the active subscriptions, once.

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
                events = await self.runtime.read(self.context_id, file_events)
                self._agent_subscriptions(events)
                by_root = self._subscriptions_by_root(events.active)
                for notification in notifications:
                    await self._admit_one(by_root, notification)

    def _subscriptions_by_root(
        self, subscriptions: tuple[EventSubscriptionRecord, ...]
    ) -> Mapping[str, tuple[tuple[int, EventSubscriptionRecord], ...]]:
        """Group the active file subscriptions by the root they resolve against.

        Each keeps its position in Context state, so matches still submit in the
        order the subscriptions were registered.
        """

        by_root: dict[str, list[tuple[int, EventSubscriptionRecord]]] = {}
        for position, record in enumerate(subscriptions):
            key = watched_root(record)
            if key is None:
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
        """Hold a deletion until it is told, any other change until it settles.

        A file already waiting keeps its first kind, so a file created and
        then written again fires `created` once. A deletion takes its place.
        Beyond `SETTLING_FILE_LIMIT` waiting files a change fires at once.
        """

        key = (record.subscription.subscription_id, relative_path)
        waiting = self._settling.get(key)
        if waiting is not None and FileChangeKind.DELETED not in (
            change,
            waiting.change,
        ):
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
        """Re-read every waiting file and fire each deletion or settled change.

        A reading that differs from the last one restarts that file's window;
        a file that is gone, unreadable or no longer subscribed stops waiting.
        One whose folder cannot be read when it fires waits again.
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
            events = await self.runtime.read(self.context_id, file_events)
            active = {
                record.subscription.subscription_id: record for record in events.active
            }
            for key, waiting in tuple(self._settling.items()):
                record = active.get(key[0])
                current: _Present | None = None
                if record is not None:
                    async with self._hold(events.now, record) as source:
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
                                current = _reading(observed)
                if key[0] in self._unread:
                    # It waits until its folder can be read again.
                    waiting.since = self._clock()
                    continue
                if waiting.change is FileChangeKind.DELETED:
                    due.append(waiting)
                    continue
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
                    due.append(waiting)
            for waiting in due:
                del self._settling[
                    (waiting.record.subscription.subscription_id, waiting.relative)
                ]
                if waiting.source_token is not None and waiting.reading is not None:
                    if len(self._fired_readings) >= SETTLING_FILE_LIMIT:
                        self._fired_readings.clear()
                    self._fired_readings[(waiting.source_token, waiting.relative)] = (
                        waiting.reading
                    )
        failed: OSError | None = None
        for waiting in due:
            try:
                await self._submit(
                    waiting.record,
                    waiting.relative,
                    waiting.change,
                    source_token=waiting.source_token,
                )
            except OSError as error:
                subscription_id = waiting.record.subscription.subscription_id
                waiting.since = self._clock()
                self._settling.setdefault((subscription_id, waiting.relative), waiting)
                self._settling_wakeup.set()
                if subscription_id not in self._unread:
                    failed = error
        if failed is not None:
            raise failed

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
                async with self.degrading():
                    with self._telling():
                        await self._settle()

    async def _submit(
        self,
        record: EventSubscriptionRecord,
        relative_path: str,
        change: FileChangeKind,
        *,
        source_token: str | None = None,
    ) -> None:
        events = await self.runtime.read(self.context_id, file_events)
        current = next(
            (
                candidate
                for candidate in events.active
                if candidate.subscription.subscription_id
                == record.subscription.subscription_id
            ),
            None,
        )
        if current is None:
            return
        async with self._hold(events.now, current) as source:
            if source is None:
                unread = self._unread.get(record.subscription.subscription_id)
                if unread is not None:
                    raise unread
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
        try:
            await self.runtime.submit(
                self.context_id, command, deadline=self.runtime.new_deadline()
            )
        except ContextRuntimeUnavailableError as error:
            if (
                error.context_id == self.context_id
                and error.failure is not ContextOwnerFailure.RECORDS_INVALID
            ):
                raise
            # The stored time stays before this change, so the next start of
            # this Context's observers owes it again.
            self._telling_failed = True
            if self._refused_inputs is not None:
                self._refused_inputs.refused(
                    self.context_id,
                    RefusedInputKind.FILE,
                    f"The change of {clip_cell(relative_path, 200)} was not told.",
                    error,
                )


class EventSourceBindingRuntime:
    """Own one watchdog observer per active Context and no filesystem poller."""

    def __init__(
        self,
        *,
        runtime: EventSourceBindingRuntimePort,
        file_sources: FileWatchAuthority,
        settle_seconds: float = FILE_SETTLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        refused_inputs: RefusedInputs | None = None,
    ) -> None:
        self._runtime = runtime
        self._refused_inputs = refused_inputs
        self._file_sources = file_sources
        self._settle_seconds = settle_seconds
        self._clock = clock
        self._bindings: dict[ContextId, _Binding] = {}
        # Files are watched only once a Context's observers start, one Context
        # after another while the API already answers. What changes from here on
        # is reported at a binding's first look, so no start waits for it.
        self._opened_ns = _file_time_ns()
        # Every Context's binding draws its entry notifications from this one
        # budget, so watches cannot spend the Host's open-file limit.
        self._entry_budget = _EntryBudget(entry_notification_budget())

    async def start(self, context_id: ContextId, task_group: TaskGroup) -> None:
        if context_id in self._bindings:
            raise RuntimeError(
                "EventSourceBindingRuntime.start: binding already exists; "
                f"context_id={context_id!r}"
            )
        await self._watch_instructions(context_id)
        binding = _Binding(
            context_id=context_id,
            runtime=self._runtime,
            entry_budget=self._entry_budget,
            file_sources=self._file_sources,
            settle_seconds=self._settle_seconds,
            clock=self._clock,
            opened_ns=self._opened_ns,
            refused_inputs=self._refused_inputs,
        )
        self._bindings[context_id] = binding
        await task_group.start(self._run, binding)

    async def _watch_instructions(self, context_id: ContextId) -> None:
        events = await self._runtime.read(context_id, file_events)
        if events.now.record.layer is not AgentRole.WORKSPACE or any(
            record.subscription.origin is EventSubscriptionOrigin.RUNTIME
            for record in events.active
        ):
            return
        command_id = CommandId(
            derive_intent_digest("workspace-instructions", context_id)
        )
        subscription = EventSubscription(
            subscription_id=registered_subscription_id(str(command_id)),
            owner_context_id=context_id,
            origin=EventSubscriptionOrigin.RUNTIME,
            source=FileEventSource(
                paths=(AGENT_INSTRUCTIONS_FILENAME,),
                changes=(FileChangeKind.CREATED, FileChangeKind.MODIFIED),
                recursive=False,
            ),
            filesystem_source=self._file_sources.workspace_source(context_id),
        )
        await self._runtime.submit(
            context_id,
            Command(
                command_id=command_id,
                name=REGISTER_EVENT_SUBSCRIPTION,
                data=RegisterEventSubscription(
                    subscription=subscription,
                    event_message_id=derive_message_id(command_id, 0),
                    occurred_at=self._runtime.command_time(),
                ),
            ),
            deadline=self._runtime.new_deadline(),
        )

    async def reconcile(self, context_id: ContextId) -> None:
        binding = self._bindings.get(context_id)
        if binding is None:
            return
        # File watching and webhook targets both reconcile from committed
        # state advances. Only a filesystem moment requires file work.
        with self._file_sources.compilation_pass():
            async with binding.degrading():
                if await binding.filesystem_moment():
                    await binding.reconcile_watches()
                    await binding.reconcile_kernel_watches()
                    await binding.announce_compared_changes()
        await self._reconcile_webhooks(context_id)

    async def _reconcile_webhooks(self, context_id: ContextId) -> None:
        endpoints = {
            str(endpoint.config.endpoint_id): endpoint
            for endpoint in self._runtime.webhook_state.endpoints
        }
        desired = {
            (endpoint_id, subscription_id)
            for endpoint_id, subscription_id in await self._runtime.read(
                context_id, webhook_subscriptions
            )
            if endpoint_id in endpoints
        }
        actual = {
            (
                str(endpoint.config.endpoint_id),
                str(target.subscription_id),
            )
            for endpoint in endpoints.values()
            for target in endpoint.config.targets
            if target.context_id == context_id
        }
        for endpoint_id, subscription_id in sorted(desired - actual):
            await self._submit_webhook_target(
                endpoints[endpoint_id], context_id, subscription_id, attach=True
            )
        for endpoint_id, subscription_id in sorted(actual - desired):
            await self._submit_webhook_target(
                endpoints[endpoint_id],
                context_id,
                SubscriptionId(subscription_id),
                attach=False,
            )

    async def _submit_webhook_target(
        self,
        endpoint: WebhookEndpointRecord,
        context_id: ContextId,
        subscription_id: SubscriptionId,
        *,
        attach: bool,
    ) -> None:
        name = ATTACH_WEBHOOK_EVENT_TARGET if attach else DETACH_WEBHOOK_EVENT_TARGET
        command_id = CommandId(
            derive_intent_digest(
                name,
                endpoint.registered_message_id,
                str(endpoint.targets_changed_by),
                context_id,
                subscription_id,
            )
        )
        change = AttachWebhookEventTarget if attach else DetachWebhookEventTarget
        await self._runtime.submit_instance(
            Command(
                command_id=command_id,
                name=name,
                data=change(
                    endpoint_id=endpoint.config.endpoint_id,
                    target=WebhookEventTarget(
                        context_id=context_id, subscription_id=subscription_id
                    ),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._runtime.command_time(),
                ),
            )
        )

    async def stop(self, context_id: ContextId) -> None:
        binding = self._bindings.get(context_id)
        if binding is None:
            self._file_sources.close_context(context_id)
            return
        await binding.aclose()
        if self._bindings.get(context_id) is binding:
            del self._bindings[context_id]
        self._file_sources.close_context(context_id)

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


__all__ = [
    "FILE_SETTLE_SECONDS",
    "SETTLING_FILE_LIMIT",
    "EventSourceBindingRuntime",
    "EventSourceBindingRuntimePort",
]
