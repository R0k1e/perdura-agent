"""Current authorization and retained physical sources for Context file watches."""

from __future__ import annotations

import os
import stat
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import (
    AbstractContextManager,
    ExitStack,
    asynccontextmanager,
    contextmanager,
)
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import islice
from pathlib import Path, PurePath, PurePosixPath
from types import MappingProxyType
from typing import Final, Protocol
from uuid import uuid4

import anyio
from anyio.to_thread import run_sync
from perdura.abi.execution.context import (
    FilesystemDirectoryPort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import EscalationKind, GrantExtent
from perdura.abi.execution.verified_route import RouteObservation, VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.events import (
    FileEventSource,
    FilesystemWatchSource,
    FileWatchDirectoryMissing,
    SubscriptionId,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
)
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
    context_shared_root,
)
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.execution.sandbox_launch import RunSandboxProfileResolver
from perdura.infra.runtime.file_event_questions import ActiveWatch, active_watches
from perdura.infra.runtime.filesystem_grant import grant_filesystem_route
from perdura.infra.runtime.native_notification import NativeNotificationRoot
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HeldFilesystemTarget,
    RetainedFilesystemDirectory,
    retain_host_directory,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.run.runtime_projection import (
    with_run_security,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict
from returns.result import Success

type _ProfileInputs = tuple[
    ContextId,
    ResolvedContext,
    CurrentFilePolicy,
    ContextFilesystemProjection,
]

type _ObservationInputs = tuple[
    ContextNow,
    BuiltContext,
    CurrentFilePolicy,
    tuple[ActiveWatch, ...],
]


@dataclass
class _CompilationPass:
    """What one reconcile pass derived, by the exact inputs it derived from.

    Owned by one task. A task spawned inside a pass copies the variable below
    but never shares the pass: outside its owning task, and outside any pass,
    every call derives afresh.
    """

    task_id: int
    profiles: list[tuple[_ProfileInputs, SandboxProfile]] = field(default_factory=list)


_PASS: ContextVar[_CompilationPass | None] = ContextVar(
    "file_watch_compilation_pass", default=None
)


def _current_pass() -> _CompilationPass | None:
    current = _PASS.get()
    if current is None or current.task_id != anyio.get_current_task().id:
        return None
    return current


class FileWatchObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    size: int
    mtime_ns: int
    ctime_ns: int
    is_directory: bool
    is_symlink: bool


class FileWatchEntry(FileWatchObservation):
    name: str


def _observed(descriptor: int) -> FileWatchObservation:
    information = os.fstat(descriptor)
    return FileWatchObservation(
        size=information.st_size,
        mtime_ns=information.st_mtime_ns,
        ctime_ns=information.st_ctime_ns,
        is_directory=stat.S_ISDIR(information.st_mode),
        is_symlink=stat.S_ISLNK(information.st_mode),
    )


# How long the notification census reads one directory under one acquisition.
# Admission waits for that long, never the event loop, which a worker thread
# leaves free. A page holds about 32 entries when each is decided on its own
# and some thousands when their directory answers for them.
_PAGE_SECONDS: Final = 0.05


@dataclass(frozen=True)
class FileWatchListing:
    """One census directory's names, and how many were read, across a yield.

    It carries names and the directory's identity, never authority: the next
    page acquires the directory again, and reads only beneath the same one,
    from `start` on.
    """

    relative: str
    identity: tuple[int, int]
    names: tuple[str, ...]
    start: int = 0


@dataclass(frozen=True)
class FileWatchPage:
    """Entries of one census directory read under one acquisition.

    `rest` names what is still to be read, or is `None` once the last entry was.
    `unread` names the entries that are there and could not be read.
    """

    entries: tuple[FileWatchEntry, ...]
    unread: tuple[str, ...]
    rest: FileWatchListing | None


@contextmanager
def _watches_unread() -> Iterator[None]:
    try:
        yield
    except ContextLifecycleRefused:
        raise
    except (OSError, ValueError) as error:
        raise OSError(f"The watches of this Agent cannot be read: {error}") from error


class HeldFileWatches(dict[SubscriptionId, "AuthorizedFileWatchSource"]):
    """The sources held now, and why each other one that is there does not read."""

    def __init__(
        self,
        held: Mapping[SubscriptionId, AuthorizedFileWatchSource] = MappingProxyType({}),
        unread: Mapping[SubscriptionId, OSError] = MappingProxyType({}),
    ) -> None:
        super().__init__(held)
        self.unread = unread


class AuthorizedFileWatchSource(Protocol):
    @property
    def notification_root(self) -> NativeNotificationRoot: ...
    def observe(self, relative: str) -> FileWatchObservation | None: ...
    async def list_directory(
        self, relative: str, *, limit: int
    ) -> tuple[FileWatchEntry, ...]: ...
    async def duplicate_entries(
        self,
        relative: str,
        names: Iterable[str],
        *,
        limit: int,
        release: ExitStack,
    ) -> dict[str, int]: ...
    def borrow_directory(self, relative: str = "") -> AbstractContextManager[int]: ...
    async def notification_page(
        self, relative: str, *, watch_directory: Callable[[int], None]
    ) -> FileWatchPage: ...
    async def notification_page_after(
        self, listing: FileWatchListing
    ) -> FileWatchPage | None: ...
    def notification_observe(self, relative: str) -> FileWatchObservation | None: ...
    @property
    def decision_inputs(self) -> object: ...


class PreparedFileWatch(Protocol):
    @property
    def specification(self) -> FileEventSource: ...
    @property
    def source(self) -> FilesystemWatchSource: ...
    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]: ...
    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...
    @property
    def refusal_aliases(self) -> FilesystemRefusalAliases: ...
    async def publish(
        self, context_id: ContextId, subscription_id: SubscriptionId, ctx: StepKernelCtx
    ) -> None: ...
    def close(self) -> None: ...


def _object(
    identity: FilesystemIdentity,
    extent: FilesystemObjectExtent = FilesystemObjectExtent.DIRECTORY,
) -> FilesystemPermissionObject:
    return FilesystemPermissionObject(
        instance_id=identity.instance_id,
        namespace=identity.namespace,
        owner_context_id=identity.owner_context_id,
        path=identity.path,
        extent=extent,
    )


@dataclass
class _WatchResource:
    lease: FilesystemDirectoryPort
    proof: FilesystemWatchSource
    storage_profile: SandboxProfile
    token: str = field(default_factory=lambda: uuid4().hex)
    directories: dict[str, FilesystemTargetPort] = field(default_factory=dict)
    # While an observation holds this source, a worker thread may read through
    # it, so a release meanwhile closes it only when the observation ends.
    held: bool = False
    released: bool = False

    def release(self) -> None:
        self.released = True
        if not self.held:
            self.close()

    def end_observation(self) -> None:
        self.held = False
        if self.released:
            self.close()

    def close(self) -> None:
        for directory in self.directories.values():
            directory.close()
        self.directories.clear()
        self.lease.close()

    def require_published(self, relative: str) -> None:
        self.lease.require_published(relative, storage_profile=self.storage_profile)

    def directory(self, relative: str) -> FilesystemTargetPort:
        self.require_published(relative)
        parts = PurePosixPath(relative)
        if parts.is_absolute() or ".." in parts.parts:
            raise ValueError("File watch names must stay relative to their source")
        self.lease.require_current()
        key = "" if str(parts) == "." else str(parts)
        observed = self.directories.get(key)
        if key and observed is not None:
            # A descendant may be recreated while the selected source stays
            # pinned. Reacquire it from that same lease, never from a Host path.
            self.directories.pop(key).close()
            observed = None
        if observed is None:
            observed = self.lease.prepare_entry(
                key, extent=FilesystemObjectExtent.DIRECTORY
            )
            self.directories[key] = observed
        observed.observe_route()
        return observed

    def requirement(
        self,
        target: FilesystemTargetPort,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.DIRECTORY,
    ) -> PermissionRequirement:
        return PermissionRequirement(
            object=_object(target.identity, extent), level=PermissionLevel.READ
        )

    def aliases(
        self,
        observation: RouteObservation,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.DIRECTORY,
    ) -> tuple[FilesystemPermissionObject, ...]:
        return tuple(
            dict.fromkeys(
                (
                    _object(observation.requested_identity, extent),
                    *(
                        _object(identity, FilesystemObjectExtent.EXACT)
                        for identity in observation.alias_identities
                    ),
                )
            )
        )


@dataclass
class _AuthorizedWatch:
    resource: _WatchResource
    policy: CurrentFilePolicy
    ownership: tuple[PermissionRequirement, ...]
    active: bool = True

    @property
    def notification_root(self) -> NativeNotificationRoot:
        self._current()
        return NativeNotificationRoot(
            self.resource.token, self.resource.lease.host_location
        )

    @property
    def decision_inputs(self) -> object:
        """What every decision this source makes reads besides the filesystem.

        Equal values decide every entry alike: the same held source, policy,
        ownership and storage boundary.
        """
        self._current()
        return (
            self.resource.token,
            self.policy,
            self.ownership,
            self.resource.storage_profile,
        )

    def _current(self) -> None:
        # `active` ends with the admission hold this source was authorized
        # under. A worker thread reads for the task that holds it.
        if not self.active:
            raise PermissionError("File watch observation scope has ended")
        self.resource.lease.require_current()

    @contextmanager
    def _admit(
        self, target: FilesystemTargetPort, extent: FilesystemObjectExtent
    ) -> Iterator[VerifiedRoute]:
        """The watch's admission boundary for one entry: grant its route for READ."""
        self._current()
        granted = grant_filesystem_route(
            self.policy,
            target,
            required_access=FileAccess.READ_ONLY,
            extent=extent,
            ownership=self.ownership,
            revision=object(),
        )
        if not isinstance(granted, Success):
            refusal = granted.failure()
            if refusal.denial is not None:
                raise refusal.denial
            raise PermissionUnavailableError(
                refusal.approval.requirements if refusal.approval else ()
            )
        grant = granted.unwrap()
        try:
            yield grant.route
        finally:
            grant.lease.end()

    def _proposal(self, relative: str, extent: FilesystemObjectExtent) -> None:
        path = PurePosixPath(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("File watch traversal must stay relative")
        identity = self.resource.lease.source_identity(relative)
        requirement = PermissionRequirement(
            object=_object(identity, extent), level=PermissionLevel.READ
        )
        aliases = tuple(
            _object(alias, FilesystemObjectExtent.EXACT)
            for alias in self.resource.proof.aliases
        )
        self._current()
        decision = self.policy.resolve(
            (requirement,),
            ownership=self.ownership,
            refusal_aliases=((requirement, aliases),),
        )
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        self.resource.require_published(relative)

    @contextmanager
    def _target(
        self, relative: str, *, directory: bool = False, notification: bool = False
    ) -> Iterator[tuple[FilesystemTargetPort, VerifiedRoute]]:
        extent = (
            FilesystemObjectExtent.DIRECTORY
            if directory
            else FilesystemObjectExtent.EXACT
        )
        self._proposal(relative, extent)
        target = self.resource.lease.prepare_entry(
            relative,
            extent=extent,
            follow_final_symlink=directory,
            follow_symlinks=not notification,
        )
        try:
            with self._admit(target, extent) as route:
                yield target, route
                target.observe_route()
                self._current()
        finally:
            target.close()

    @staticmethod
    @contextmanager
    def _readable(target: FilesystemTargetPort, route: VerifiedRoute) -> Iterator[int]:
        # The borrowed descriptor is locked for this thread, and a worker
        # thread reads beneath it, so only the opening happens under the lock.
        with target.borrow_descriptor(route) as descriptor:
            readable = os.open(
                ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=descriptor
            )
        try:
            yield readable
        finally:
            os.close(readable)

    @contextmanager
    def _notification_directory(
        self, relative: str
    ) -> Iterator[tuple[FilesystemTargetPort, int]]:
        with self._target(relative, directory=True, notification=True) as (
            target,
            route,
        ):
            with self._readable(target, route) as readable:
                yield target, readable

    async def notification_page(
        self, relative: str, *, watch_directory: Callable[[int], None]
    ) -> FileWatchPage:
        """The first authorized entries of one directory, and what is left.

        The directory is fully acquired, its route, lease and storage boundary
        checked, and armed before its names are listed. A worker thread reads
        its entries for one `_PAGE_SECONDS`, and the acquisition is checked
        again after the last, any failure of that closing check discarding the
        page.
        """
        with self._notification_directory(relative) as (parent, descriptor):
            watch_directory(descriptor)

            def read() -> FileWatchPage:
                information = os.fstat(descriptor)
                return self._notification_names(
                    parent,
                    FileWatchListing(
                        relative=relative,
                        identity=(information.st_dev, information.st_ino),
                        names=tuple(os.listdir(descriptor)),
                    ),
                )

            return await run_sync(read)

    async def notification_page_after(
        self, listing: FileWatchListing
    ) -> FileWatchPage | None:
        """The next page of a listing, under a fresh acquisition of its directory.

        Bracketed as the first page is. `None` when the directory acquired now
        is not the one the listing came from: its names describe another one.
        """
        with self._notification_directory(listing.relative) as (parent, descriptor):
            information = os.fstat(descriptor)
            if (information.st_dev, information.st_ino) != listing.identity:
                return None
            return await run_sync(self._notification_names, parent, listing)

    def _notification_names(
        self, parent: FilesystemTargetPort, listing: FileWatchListing
    ) -> FileWatchPage:
        entries: list[FileWatchEntry] = []
        unread: list[str] = []
        started = time.monotonic()
        read = listing.start
        apart = self._names_apart(parent, listing.relative)
        for name in listing.names[listing.start :]:
            try:
                observed = self._read_child(
                    parent, listing.relative, name, apart, _observed, notification=True
                )
            except PermissionError:
                unread.append(name)
                observed = None
            if observed is not None:
                entries.append(FileWatchEntry(name=name, **observed.model_dump()))
            read += 1
            if time.monotonic() - started >= _PAGE_SECONDS:
                break
        return FileWatchPage(
            entries=tuple(entries),
            unread=tuple(unread),
            rest=replace(listing, start=read) if read < len(listing.names) else None,
        )

    def _names_apart(
        self, parent: FilesystemTargetPort, relative: str
    ) -> frozenset[str] | None:
        """The entries of a held directory to decide on their own, `None` for all.

        The directory was acquired and decided under this policy, and a file
        read is refused only by a protected path or a storage boundary. An
        entry that leads to neither, nor to another source, is decided with it.
        """
        lease = self.resource.lease
        if not isinstance(lease, RetainedFilesystemDirectory) or not isinstance(
            parent, HeldFilesystemTarget
        ):
            return None
        apart = lease.names_apart(
            parent, relative, storage_profile=self.resource.storage_profile
        )
        if apart is None:
            return None
        requested = lease.requested_child_identity(parent._path.canonical_path)
        for path in (parent.identity.path, requested.path):
            protected = self.policy.protected_names_in(PurePath(path))
            if protected is None:
                return None
            apart |= protected
        return apart

    def _read_child[T](
        self,
        parent: FilesystemTargetPort,
        relative: str,
        name: str,
        apart: frozenset[str] | None,
        read: Callable[[int], T],
        *,
        notification: bool = False,
    ) -> T | None:
        """Read one entry of a held directory, `None` when it is gone.

        The caller proves the directory again after the last entry. An entry
        `apart` names, and every link, takes a full acquisition of its own.
        """
        lease = self.resource.lease
        try:
            if (
                apart is not None
                and name not in apart
                and isinstance(lease, RetainedFilesystemDirectory)
                and isinstance(parent, HeldFilesystemTarget)
            ):
                opened = lease.open_child(parent, name)
                if opened is not None:
                    try:
                        return read(opened)
                    finally:
                        os.close(opened)
            with self._target(
                str(PurePosixPath(relative) / name), notification=notification
            ) as (target, route):
                with target.borrow_descriptor(route) as descriptor:
                    return read(descriptor)
        except (FileNotFoundError, NotADirectoryError):
            return None

    def notification_observe(self, relative: str) -> FileWatchObservation | None:
        return self._observe(relative, notification=True)

    @contextmanager
    def borrow_directory(self, relative: str = "") -> Iterator[int]:
        with self._directory(relative) as (_, readable):
            yield readable

    @contextmanager
    def _directory(self, relative: str) -> Iterator[tuple[FilesystemTargetPort, int]]:
        self._proposal(relative, FilesystemObjectExtent.DIRECTORY)
        target = self.resource.directory(relative)
        with self._admit(target, FilesystemObjectExtent.DIRECTORY) as route:
            with self._readable(target, route) as readable:
                yield target, readable
            target.observe_route()
            self._current()

    def _observe(
        self, relative: str, *, notification: bool = False
    ) -> FileWatchObservation | None:
        try:
            with self._target(relative, notification=notification) as (
                target,
                route,
            ):
                with target.borrow_descriptor(route) as descriptor:
                    return _observed(descriptor)
        except (FileNotFoundError, NotADirectoryError):
            return None

    def observe(self, relative: str) -> FileWatchObservation | None:
        return self._observe(relative)

    async def list_directory(
        self, relative: str, *, limit: int
    ) -> tuple[FileWatchEntry, ...]:
        """At most `limit` + 1 entries of one directory, read in a worker thread."""
        if limit < 0:
            raise ValueError("File watch listing limit must be nonnegative")
        with self._directory(relative) as (parent, descriptor):

            def read() -> tuple[FileWatchEntry, ...]:
                with os.scandir(descriptor) as listing:
                    observed = self._children(
                        parent, relative, (entry.name for entry in listing), _observed
                    )
                    return tuple(
                        FileWatchEntry(name=name, **entry.model_dump())
                        for name, entry in islice(observed, limit + 1)
                    )

            return await run_sync(read)

    async def duplicate_entries(
        self,
        relative: str,
        names: Iterable[str],
        *,
        limit: int,
        release: ExitStack,
    ) -> dict[str, int]:
        """A descriptor of each named entry but links, at most `limit` of them.

        `release` closes every descriptor this opens.
        """

        def duplicate(descriptor: int) -> int | None:
            if stat.S_ISLNK(os.fstat(descriptor).st_mode):
                return None
            duplicated = os.dup(descriptor)
            release.callback(os.close, duplicated)
            return duplicated

        with self._directory(relative) as (parent, _):
            opened = self._children(parent, relative, names, duplicate)
            return await run_sync(lambda: dict(islice(opened, limit)))

    def _children[T](
        self,
        parent: FilesystemTargetPort,
        relative: str,
        names: Iterable[str],
        read: Callable[[int], T | None],
    ) -> Iterator[tuple[str, T]]:
        apart = self._names_apart(parent, relative)
        for name in names:
            value = self._read_child(parent, relative, name, apart, read)
            if value is not None:
                yield name, value


@dataclass
class _PreparedWatch:
    authority: FileWatchAuthority
    specification: FileEventSource
    source: FilesystemWatchSource
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    target: FilesystemTargetPort
    resource: _WatchResource
    refusal_aliases: FilesystemRefusalAliases
    transferred: bool = False

    async def publish(
        self, context_id: ContextId, subscription_id: SubscriptionId, ctx: StepKernelCtx
    ) -> None:
        if context_id != ctx.context_id:
            raise PermissionError("Prepared file source belongs to another Context")
        async with ctx.admit_filesystem_route(
            self.target,
            required_access=FileAccess.READ_ONLY,
            extent=FilesystemObjectExtent.DIRECTORY,
        ):
            self.resource.lease.require_current()
            for directory in self.resource.directories.values():
                directory.observe_route()
            key = (context_id, subscription_id)
            previous = self.authority._resources.get(key)
            if previous is not None:
                if previous.proof != self.source:
                    raise PermissionError(
                        "Subscription already holds another file source"
                    )
                previous.lease.require_current()
                return
            self.authority._resources[key] = self.resource
            self.transferred = True

    def close(self) -> None:
        self.target.close()
        if not self.transferred:
            self.resource.close()


class WatchedContexts(ContextReads, Protocol):
    async def now(self, context_id: ContextId) -> ContextNow: ...


@dataclass
class FileWatchAuthority:
    contexts: WatchedContexts
    configurations: ContextRuntimeQueries
    coordinator: ContextAdmissionCoordinator
    filesystems: CurrentRunFilesystem
    directories: ContextDirectories
    instance: Callable[[], InstanceRows]
    profile: RunSandboxProfileResolver
    _resources: dict[tuple[ContextId, SubscriptionId], _WatchResource] = field(
        default_factory=dict, init=False
    )
    # The watches of each Context that cannot be observed now, "" for all of them.
    _unheard: dict[ContextId, set[str]] = field(default_factory=dict, init=False)

    def unheard(self, context_id: ContextId) -> frozenset[str]:
        return frozenset(self._unheard.get(context_id, ()))

    def set_heard(self, context_id: ContextId, name: str, *, heard: bool) -> None:
        names = self._unheard.setdefault(context_id, set())
        (names.discard if heard else names.add)(name)

    async def _storage_profile(
        self,
        state: ContextNow,
        configuration: BuiltContext,
        projection: ContextFilesystemProjection,
        policy: CurrentFilePolicy,
    ) -> SandboxProfile:
        """The Context's storage publication profile under its present authority.

        A watch outlives whatever registered it, so the Context's current
        configuration and file policy, under the flags the watch recorded,
        decide what its storage guard publishes.
        """
        self.coordinator.require_held()
        owner = state.record.context_id
        inputs: _ProfileInputs = (owner, configuration, policy, projection)
        compiled = _current_pass()
        if compiled is not None:
            for previous, profile in compiled.profiles:
                if previous == inputs:
                    return profile
        root = self.directories.instance_root
        profile = (
            await run_sync(
                partial(
                    self.profile.compile_for_owner,
                    policy=policy,
                    configuration=configuration,
                    projection=projection,
                    runtime_root=context_runtime_root(root, owner),
                    environment_root=context_environment_root(root, owner),
                    media_inputs_root=context_media_inputs_root(root, owner),
                    constructor_private_tmp=False,
                    runtime_ipc_root=None,
                    isolation_released=False,
                    publication_only=True,
                    constructs_process_home=True,
                )
            )
        ).profile
        if compiled is not None:
            compiled.profiles.append((inputs, profile))
        return profile

    @asynccontextmanager
    async def _observation_inputs(
        self,
        context_id: ContextId,
        records: tuple[EventSubscriptionRecord, ...],
    ) -> AsyncIterator[_ObservationInputs | None]:
        """Hold current watch authority, preparing missing Plugin views outside it.

        The observer's lifetime owns preparation. A close must be able to
        commit and cancel that lifetime even while preparation is blocked.
        Once preparation completes, re-read the actual configuration, policy
        and subscriptions before retaining or reading any filesystem source.
        What cannot be read is an `OSError`, never an Agent without watches.
        """

        for _attempt in range(3):
            async with self.coordinator.hold():
                with _watches_unread():
                    current, active = await self.contexts.read(
                        context_id, partial(active_watches, records=records)
                    )
                if not active:
                    yield None
                    return
                try:
                    with _watches_unread():
                        policy = await self.configurations.runtime_file_policy(current)
                        configuration = (
                            await self.configurations.read_configuration_held(current)
                        )
                except ContextLifecycleRefused:
                    # It or an Agent above it is closing: it watches nothing.
                    yield None
                    return
                if self.configurations.materialized_runtime(configuration) is not None:
                    yield current, BuiltContext(configuration), policy, active
                    return
            with _watches_unread():
                await self.configurations.prepare_configuration(configuration)
        raise OSError("The configuration of this Agent kept changing")

    @contextmanager
    def compilation_pass(self) -> Iterator[None]:
        """Derive each watch storage profile and runtime source once per pass.

        Inside the pass a result is reused only for the exact same Context,
        configuration, file policy, projection and Instance Contexts; anything
        else derives afresh. Every held source's liveness and every access
        decision is still checked on each acquisition. The next pass derives
        afresh, so Host geometry is re-resolved at least once per Context
        advance or notification.
        """
        if _current_pass() is not None:
            yield
            return
        token = _PASS.set(_CompilationPass(anyio.get_current_task().id))
        try:
            yield
        finally:
            _PASS.reset(token)

    async def _preparation_profile(self, ctx: StepKernelCtx) -> SandboxProfile:
        async with self.coordinator.held():
            return await self._preparation_profile_held(ctx)

    async def _preparation_profile_held(self, ctx: StepKernelCtx) -> SandboxProfile:
        self.coordinator.require_held()
        current = await self.contexts.now(ctx.context_id)
        configuration = await self.configurations.configuration_for_held(current)
        policy = await self.configurations.runtime_file_policy(current)
        return await self._storage_profile(
            current,
            configuration,
            self.filesystems.context_projection_held(configuration),
            policy,
        )

    def _sources(self) -> FilesystemSourceRegistry:
        bindings = [
            source_binding(
                LOCAL_INSTANCE_ID,
                Path("/"),
                FilesystemNamespace.HOST,
                None,
                resolve=Path.resolve,
            )
        ]
        for entry in self.instance().contexts.entries:
            owner = entry.intent.context_id
            roots = self.directories.roots(owner)
            bindings.append(
                source_binding(
                    LOCAL_INSTANCE_ID,
                    roots.workspace,
                    roots.workspace_namespace,
                    roots.workspace_owner_context_id,
                    logical_root="/workspace"
                    if roots.workspace_namespace is FilesystemNamespace.TASK
                    else None,
                    resolve=Path.resolve,
                )
            )
            shared = context_shared_root(self.directories.instance_root, owner)
            if shared.exists():
                bindings.append(
                    source_binding(
                        LOCAL_INSTANCE_ID,
                        shared,
                        FilesystemNamespace.TASK,
                        owner,
                        logical_root="/agent",
                        resolve=Path.resolve,
                    )
                )
        return FilesystemSourceRegistry(
            instance_id=LOCAL_INSTANCE_ID, bindings=tuple(bindings)
        )

    def workspace_source(self, context_id: ContextId) -> FilesystemWatchSource:
        """The directory the Host provisioned for a workspace's instructions."""
        root = self.directories.roots(context_id).workspace
        identity = self._sources().object_at(root.resolve()).identity
        return FilesystemWatchSource(
            identity=identity, requested_identity=identity, aliases=()
        )

    def _resource(
        self,
        lease: FilesystemDirectoryPort,
        proof: FilesystemWatchSource,
        storage_profile: SandboxProfile,
    ) -> _WatchResource:
        if lease.identity != proof.identity:
            raise PermissionError("Retained file source has another identity")
        lease.require_current()
        return _WatchResource(lease, proof, storage_profile)

    async def prepare(
        self, source: FileEventSource, ctx: StepKernelCtx
    ) -> PreparedFileWatch:
        path = source.directory
        if path is None:
            path = (
                str(ctx.shared_dir)
                if source.root is DataPlaneContentRoot.CONTEXT_SHARED
                else str(ctx.workdir)
            )
        if not Path(path).is_absolute():
            raise ValueError(
                "File subscriptions require their actual absolute Task directory"
            )
        specification = source
        prepare_directory = (
            ctx.prepare_host_resource_target
            if source.directory is not None
            else ctx.prepare_file_service_target
        )
        target: FilesystemTargetPort | None = None
        if len(source.paths) == 1 and not any(
            mark in source.paths[0] for mark in "*?["
        ):
            candidate = str(Path(path) / source.paths[0])
            try:
                target = await prepare_directory(
                    candidate,
                    required_access=FileAccess.READ_ONLY,
                    extent=FilesystemObjectExtent.DIRECTORY,
                )
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                path = candidate
                specification = source.model_copy(
                    update={"directory": candidate, "paths": ("*",)}
                )
        if target is None:
            try:
                target = await prepare_directory(
                    path,
                    required_access=FileAccess.READ_ONLY,
                    extent=FilesystemObjectExtent.DIRECTORY,
                )
            except FileNotFoundError as error:
                raise FileWatchDirectoryMissing(os.path.normpath(path)) from error
        resource: _WatchResource | None = None
        lease: FilesystemDirectoryPort | None = None
        try:
            admission = await ctx.admit_filesystem(
                target,
                required_access=FileAccess.READ_ONLY,
                extent=FilesystemObjectExtent.DIRECTORY,
            )
            requirement = admission.requirement
            lease = target.retain_directory(admission.observation)
            proof = FilesystemWatchSource(
                identity=target.identity,
                requested_identity=admission.observation.requested_identity,
                aliases=admission.observation.alias_identities,
            )
            if specification.directory is not None:
                specification = specification.model_copy(
                    update={"directory": target.canonical_path}
                )
            resource = self._resource(
                lease, proof, await self._preparation_profile(ctx)
            )
            requirements = [requirement]
            refusal_aliases = [(requirement, admission.refusal_aliases)]
            for pattern in specification.paths:
                components = pattern.split("/")[:-1]
                if any(
                    any(mark in component for mark in "*?[") for component in components
                ):
                    continue
                relative = "/".join(components)
                if not relative:
                    continue
                try:
                    directory = resource.directory(relative)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                child_requirement = resource.requirement(directory)
                requirements.append(child_requirement)
                refusal_aliases.append(
                    (child_requirement, resource.aliases(directory.observe_route()))
                )
            return _PreparedWatch(
                self,
                specification,
                proof,
                tuple(dict.fromkeys(requirements)),
                ctx.filesystem_ownership,
                target,
                resource,
                tuple(refusal_aliases),
            )
        except BaseException:
            target.close()
            if resource is not None:
                resource.close()
            elif lease is not None:
                lease.close()
            raise

    def _recover(
        self, proof: FilesystemWatchSource, storage_profile: SandboxProfile
    ) -> _WatchResource | None:
        sources = self._sources()
        ranges = sources.native_ranges(_object(proof.identity))
        if len(ranges) != 1:
            return None
        lease = retain_host_directory(
            Path(ranges[0].path),
            proof.identity,
            proof.aliases,
            requested_identity=proof.requested_identity,
            storage_profile=storage_profile,
        )
        if sources.object_at(lease.host_path).identity != proof.identity:
            lease.close()
            return None
        return self._resource(lease, proof, storage_profile)

    def _authorized_resource_held(
        self,
        current: ContextNow,
        record: EventSubscriptionRecord,
        proof: FilesystemWatchSource,
        projection: ContextFilesystemProjection,
        policy: CurrentFilePolicy,
        storage_profile: SandboxProfile,
    ) -> _AuthorizedWatch | None:
        self.coordinator.require_held()
        key = (current.record.context_id, record.subscription.subscription_id)
        resource = self._resources.get(key)
        if resource is None:
            resource = self._recover(proof, storage_profile)
            if resource is not None:
                self._resources[key] = resource
        if resource is None:
            return None
        if resource.proof != proof:
            raise PermissionError("Registered file source changed its canonical origin")
        resource.lease.require_current()
        resource.storage_profile = storage_profile
        resource.require_published("")
        context_requirement = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=current.record.context_id,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        ownership = tuple(
            dict.fromkeys(
                (
                    *projection.ownership(LOCAL_INSTANCE_ID, resolve=Path.resolve),
                    *resource.lease.ownership,
                    context_requirement,
                )
            )
        )
        requirement = PermissionRequirement(
            object=_object(proof.identity), level=PermissionLevel.READ
        )
        aliases = (
            _object(proof.requested_identity),
            *(
                _object(identity, FilesystemObjectExtent.EXACT)
                for identity in proof.aliases
            ),
        )
        decision = policy.resolve(
            (context_requirement, requirement),
            ownership=ownership,
            refusal_aliases=((requirement, aliases),),
        )
        if not decision.permits_effect:
            raise PermissionError("The permissions of this Agent do not allow it")
        return _AuthorizedWatch(resource, policy, ownership)

    @asynccontextmanager
    async def hold_many(
        self, state: ContextNow, records: tuple[EventSubscriptionRecord, ...]
    ) -> AsyncIterator[HeldFileWatches]:
        """Hold every source that may be read now.

        A folder that is not there is left out; any other reason, also that the
        Agent's permissions refuse it, is in `unread`.
        """
        async with self._observation_inputs(
            state.record.context_id, records
        ) as observation:
            if observation is None:
                yield HeldFileWatches()
                return
            current, configuration, policy, active = observation
            # Every watch reads the Context's folders.
            projection = self.filesystems.context_projection_held(configuration)
            selected: dict[SubscriptionId, _AuthorizedWatch] = {}
            unread: dict[SubscriptionId, OSError] = {}
            try:
                for watch in active:
                    record = watch.record
                    subscription_id = record.subscription.subscription_id
                    proof = record.subscription.filesystem_source
                    if proof is None:
                        continue
                    try:
                        flagged = with_run_security(policy, watch.flags)
                        source = self._authorized_resource_held(
                            current,
                            record,
                            proof,
                            projection,
                            self._subscription_policy(
                                current, flagged, record.subscription
                            ),
                            await self._storage_profile(
                                current, configuration, projection, flagged
                            ),
                        )
                        if source is not None:
                            source.resource.held = True
                            selected[subscription_id] = source
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except (OSError, ValueError) as error:
                        unread[subscription_id] = OSError(
                            f"{proof.requested_identity.path}: {error}"
                        )
                yield HeldFileWatches(selected, unread)
            finally:
                for source in selected.values():
                    source.active = False
                    source.resource.end_observation()

    def _subscription_policy(
        self,
        state: ContextNow,
        policy: CurrentFilePolicy,
        subscription: HeldSubscription,
    ) -> CurrentFilePolicy:
        """The policy one subscription observes with.

        Its observations read the Context's workspace grants and the Allow
        once its registration took on a card that named this watch, while
        the watch is active. The person allowed watching the folder, so the
        grant of that folder, in Settings too, covers the entries the watch
        reads below it.
        """
        granted = subscription.allowed_once
        folder = (
            subscription.source.directory
            if isinstance(subscription.source, FileEventSource)
            else None
        )
        watched = tuple(
            entry.model_copy(update={"extent": GrantExtent.CONTAINING})
            for entry in (
                *policy.lineage.always_allow,
                *policy.lineage.workspace_grants,
                *granted,
            )
            if entry.kind is EscalationKind.READ_PROTECTED and entry.target == folder
        )
        if not granted and not watched:
            return policy
        return policy.model_copy(
            update={"granted": tuple(dict.fromkeys((*granted, *watched)))}
        )

    async def current_policy(self, state: ContextNow) -> CurrentFilePolicy:
        """The current file policy of this Context and every ancestor, as one value.

        Every grant, rule and goal epoch in the lineage is part of it, so two
        equal values decide every file watch request alike.
        """
        async with self.coordinator.held():
            return await self.configurations.runtime_file_policy(
                await self.contexts.now(state.record.context_id)
            )

    def release(self, context_id: ContextId, subscription_id: SubscriptionId) -> None:
        resource = self._resources.pop((context_id, subscription_id), None)
        if resource is not None:
            resource.release()

    def close_context(self, context_id: ContextId) -> None:
        self._unheard.pop(context_id, None)
        for key in tuple(self._resources):
            if key[0] == context_id:
                self.release(*key)
