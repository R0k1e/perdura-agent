"""Held filesystem observations; authorization remains with the caller.

Native sealing requires the launch owner's actual bind intents and bootstrap
observation. Pure descriptor walking alone does not attest a Task namespace.
Rechecks detect replacement; they do not promise an atomic byte snapshot.
"""

from __future__ import annotations

import asyncio
import errno
import os
import posixpath
import stat
import sys
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Protocol, Self

from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox import (
    SandboxProfile,
    private_home_read_crosses,
    process_home_has_host_lower,
    sandbox_profile_excludes_path,
    sandbox_profile_write_veto,
)
from perdura.abi.execution.syscall import OperationOrigin
from perdura.abi.execution.verified_route import RouteObservation, VerifiedRoute
from perdura.abi.plugin.permission import FilesystemObjectExtent, PermissionRequirement
from perdura.infra.process.process_liveness import capture_process_identity
from perdura.infra.runtime.sandbox.bootstrap_view import (
    BootstrapViewObservation,
    LinuxNamespaceView,
    MacOSHostView,
)
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceBinding,
    FilesystemSourceRegistry,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    RunId,
    StepId,
)


class CallFilesystemView(Protocol):
    """The files one execution holds, as a call prepares its targets."""

    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def host_resources(self) -> HostFilesystemResources: ...

    def prepare_target(
        self,
        path: str,
        extent: FilesystemObjectExtent,
        *,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort: ...

    def prepare_creation(self, path: str) -> FilesystemCreationPort: ...


class FilesystemViewLookup(Protocol):
    """Where a call finds the files its execution holds."""

    def lookup(
        self, instance_id: InstanceId, context_id: ContextId, run_id: RunId | None
    ) -> CallFilesystemView: ...


@dataclass(frozen=True)
class _ObjectIdentity:
    device: int
    inode: int
    kind: int

    @classmethod
    def from_stat(cls, value: os.stat_result) -> _ObjectIdentity:
        return cls(value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode))


class _HeldDescriptor:
    def __init__(self, descriptor: int) -> None:
        self._descriptor = os.dup(descriptor)
        self.identity = _ObjectIdentity.from_stat(os.fstat(self._descriptor))
        self._lock = RLock()
        self._closed = False

    @contextmanager
    def borrow(self) -> Iterator[int]:
        with self._lock:
            if self._closed:
                raise PermissionError("Filesystem descriptor lease has ended")
            if _ObjectIdentity.from_stat(os.fstat(self._descriptor)) != self.identity:
                raise PermissionError("Filesystem descriptor identity changed")
            yield self._descriptor

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                os.close(self._descriptor)


class HeldDirectoryAnchor:
    """Own a duplicate of an already selected directory descriptor."""

    def __init__(
        self, descriptor: int, *, route: HeldPath | None = None, host_root: bool = False
    ) -> None:
        self._held = _HeldDescriptor(descriptor)
        self._route = route
        self._host_root = host_root
        if self._held.identity.kind != stat.S_IFDIR:
            self._held.close()
            raise NotADirectoryError("Filesystem anchor must be a directory")

    @property
    def host_origin_path(self) -> PurePosixPath | None:
        if self._host_root:
            return PurePosixPath("/")
        if self._route is None:
            return None
        origin = self._route._anchor.host_origin_path
        return (
            None
            if origin is None
            else origin / self._route.canonical_path.relative_to("/")
        )

    def _host_root_anchor(self) -> HeldDirectoryAnchor | None:
        if self._host_root:
            return self
        return None if self._route is None else self._route._anchor._host_root_anchor()

    def require_current(self) -> None:
        if self._route is not None:
            self._route.require_current()
        with self._held.borrow():
            pass

    def close(self) -> None:
        self._held.close()
        if self._route is not None:
            self._route.close()


class HeldFileAnchor:
    """Own one already selected regular file, without exposing its parent."""

    def __init__(self, descriptor: int, *, route: HeldPath | None = None) -> None:
        self._held = _HeldDescriptor(descriptor)
        self._route = route
        if self._held.identity.kind != stat.S_IFREG:
            self._held.close()
            raise PermissionError("Exact file anchor requires a regular file")

    @property
    def host_origin_path(self) -> PurePosixPath | None:
        if self._route is None:
            return None
        origin = self._route._anchor.host_origin_path
        return (
            None
            if origin is None
            else origin / self._route.canonical_path.relative_to("/")
        )

    def _host_root_anchor(self) -> HeldDirectoryAnchor | None:
        return None if self._route is None else self._route._anchor._host_root_anchor()

    def require_current(self) -> None:
        if self._route is not None:
            self._route.require_current()
        with self._held.borrow():
            pass

    def close(self) -> None:
        self._held.close()
        if self._route is not None:
            self._route.close()


def _absolute(value: str) -> PurePosixPath:
    if not value.startswith("/") or value.startswith("//") or "\x00" in value:
        raise ValueError("Filesystem view paths must be absolute POSIX paths")
    return PurePosixPath(value)


def _mount_id(descriptor: int) -> int | None:
    if sys.platform != "linux":
        return None
    # This is the Host's proc view, never a pathname from the captured Task.
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as information:
        for line in information:
            if line.startswith("mnt_id:"):
                return int(line.partition(":")[2].strip())
    raise PermissionError("Host proc view did not identify the held mount")


@dataclass(frozen=True)
class _Component:
    path: PurePosixPath
    identity: _ObjectIdentity
    link: str | None
    mount_id: int | None


@dataclass(frozen=True)
class HeldChildEntry:
    """One entry read beneath a held directory, with what deciding it needs.

    Everything is `None` when the caller must take the full acquisition
    instead: for a link, which a held child never follows or decides, and for
    a parent whose route is not the plain canonical path below its source.
    """

    information: os.stat_result | None
    identity: FilesystemIdentity | None
    requested_identity: FilesystemIdentity | None


def _open_component(parent: int, name: str) -> int:
    flags = os.O_CLOEXEC | os.O_NOFOLLOW
    if sys.platform == "linux":
        return os.open(name, flags | os.O_PATH, dir_fd=parent)
    # Portable mechanical tests open only regular files/directories, never
    # devices or FIFOs. macOS has no per-Task mount namespace to attest.
    observed = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISLNK(observed.st_mode) and sys.platform == "darwin":
        # O_NOFOLLOW rejects even O_SYMLINK on Darwin. O_SYMLINK selects the
        # link inode; EVTONLY needs no content access if the entry races to a
        # different kind. The caller compares fstat with the captured lstat.
        return os.open(name, os.O_CLOEXEC | os.O_EVTONLY | os.O_SYMLINK, dir_fd=parent)
    if not (stat.S_ISDIR(observed.st_mode) or stat.S_ISREG(observed.st_mode)):
        raise PermissionError("Unsupported portable filesystem object")
    descriptor = os.open(name, flags | os.O_RDONLY | os.O_NONBLOCK, dir_fd=parent)
    if _ObjectIdentity.from_stat(os.fstat(descriptor)) != _ObjectIdentity.from_stat(
        observed
    ):
        os.close(descriptor)
        raise PermissionError("Filesystem component changed during open")
    return descriptor


class HeldPath:
    """An unclassified held target in one directory view, with no policy grant."""

    def __init__(
        self,
        anchor: HeldDirectoryAnchor,
        requested: str,
        canonical: PurePosixPath,
        components: tuple[_Component, ...],
        descriptor: int,
        follow_final_symlink: bool = True,
        follow_symlinks: bool = True,
    ) -> None:
        self._anchor = anchor
        self._requested = requested
        self.canonical_path = canonical
        self._components = components
        self._follow_final_symlink = follow_final_symlink
        self._follow_symlinks = follow_symlinks
        self._held = _HeldDescriptor(descriptor)

    @property
    def alias_paths(self) -> tuple[PurePosixPath, ...]:
        return tuple(
            dict.fromkeys(
                (
                    PurePosixPath(posixpath.normpath(self._requested)),
                    *(item.path for item in self._components if item.link is not None),
                )
            )
        )

    @contextmanager
    def borrow_descriptor(self) -> Iterator[int]:
        with self._held.borrow() as descriptor:
            yield descriptor

    def retain_parent(self) -> HeldParentEntry:
        if self.canonical_path == PurePosixPath("/"):
            raise PermissionError("The filesystem root has no parent entry")
        requested_parent = self._requested.rpartition("/")[0] or "/"
        parent = walk_anchored(self._anchor, requested_parent)
        if parent.canonical_path != self.canonical_path.parent:
            parent.close()
            parent = walk_anchored(self._anchor, str(self.canonical_path.parent))
        aliases = tuple(
            item
            for item in self._components
            if item.link is not None and item.path != self.canonical_path
        )
        return HeldParentEntry(parent, self.canonical_path.name, aliases)

    @contextmanager
    def borrow_parent(self) -> Iterator[tuple[int, str]]:
        parent = self.retain_parent()
        try:
            with parent.borrow_parent() as entry:
                yield entry
        finally:
            parent.close()

    def require_current(self) -> None:
        with self._held.borrow():
            current = walk_anchored(
                self._anchor,
                self._requested,
                follow_final_symlink=self._follow_final_symlink,
                follow_symlinks=self._follow_symlinks,
            )
            try:
                if (
                    current.canonical_path != self.canonical_path
                    or current._components != self._components
                    or current._held.identity != self._held.identity
                ):
                    raise PermissionError("Filesystem target route changed")
            finally:
                current.close()

    def read_bytes(self, *, limit: int) -> bytes:
        """Read the held object after caller authorization, with bounded output.

        Linux O_PATH upgrade uses the protected Host proc view while owning the
        descriptor lease. It checks the upgraded kernel object before reading.
        This is not a reopening of the caller's logical pathname.
        """
        if limit < 0:
            raise ValueError("Filesystem read limit must be nonnegative")
        with self._held.borrow() as descriptor:
            if self._held.identity.kind != stat.S_IFREG:
                raise PermissionError("Byte reads require a regular file")
            readable = (
                os.open(
                    f"/proc/self/fd/{descriptor}",
                    os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK,
                )
                if sys.platform == "linux"
                else os.dup(descriptor)
            )
            try:
                if _ObjectIdentity.from_stat(os.fstat(readable)) != self._held.identity:
                    raise PermissionError(
                        "Filesystem read upgrade changed kernel object"
                    )
                chunks: list[bytes] = []
                position = 0
                while position <= limit:
                    chunk = os.pread(
                        readable, min(65536, limit + 1 - position), position
                    )
                    if not chunk:
                        break
                    chunks.append(chunk)
                    position += len(chunk)
                if position > limit:
                    raise ValueError(
                        "Filesystem object exceeds the requested read limit"
                    )
                return b"".join(chunks)
            finally:
                os.close(readable)

    def close(self) -> None:
        self._held.close()


def walk_anchored(
    anchor: HeldDirectoryAnchor,
    path: str,
    *,
    follow_final_symlink: bool = True,
    follow_symlinks: bool = True,
) -> HeldPath:
    """Resolve names and links inside a held root without reading file bytes."""
    _absolute(path)
    pending = deque(path.split("/"))
    names: list[str] = []
    components: list[_Component] = []
    links = 0
    with anchor._held.borrow() as root:
        directories = [os.dup(root)]
        try:
            while pending:
                name = pending.popleft()
                if name in ("", "."):
                    continue
                if name == "..":
                    if names:
                        names.pop()
                        os.close(directories.pop())
                    continue
                parent = directories[-1]
                observed = os.stat(name, dir_fd=parent, follow_symlinks=False)
                identity = _ObjectIdentity.from_stat(observed)
                canonical = PurePosixPath("/", *names, name)
                if stat.S_ISLNK(observed.st_mode):
                    if not follow_symlinks:
                        raise OSError(
                            errno.ELOOP, "Filesystem route contains a symlink", path
                        )
                    links += 1
                    if links > 40:
                        raise OSError(errno.ELOOP, "Filesystem symlink limit exceeded")
                    target = os.readlink(name, dir_fd=parent)
                    if (
                        _ObjectIdentity.from_stat(
                            os.stat(name, dir_fd=parent, follow_symlinks=False)
                        )
                        != identity
                    ):
                        raise PermissionError(
                            "Filesystem symlink changed during capture"
                        )
                    components.append(
                        _Component(canonical, identity, target, _mount_id(parent))
                    )
                    if not pending and not follow_final_symlink:
                        descriptor = _open_component(parent, name)
                        try:
                            if (
                                _ObjectIdentity.from_stat(os.fstat(descriptor))
                                != identity
                            ):
                                raise PermissionError(
                                    "Filesystem link changed during open"
                                )
                            return HeldPath(
                                anchor,
                                path,
                                canonical,
                                tuple(components),
                                descriptor,
                                follow_final_symlink=False,
                                follow_symlinks=follow_symlinks,
                            )
                        finally:
                            os.close(descriptor)
                    if target.startswith("/"):
                        while len(directories) > 1:
                            os.close(directories.pop())
                        names.clear()
                    pending.extendleft(reversed(target.split("/")))
                    continue
                descriptor = _open_component(parent, name)
                try:
                    if _ObjectIdentity.from_stat(os.fstat(descriptor)) != identity:
                        raise PermissionError(
                            "Filesystem component changed during capture"
                        )
                    components.append(
                        _Component(canonical, identity, None, _mount_id(descriptor))
                    )
                    if pending:
                        if identity.kind != stat.S_IFDIR:
                            raise NotADirectoryError(name)
                        directories.append(descriptor)
                        descriptor = -1
                        names.append(name)
                    else:
                        return HeldPath(
                            anchor,
                            path,
                            canonical,
                            tuple(components),
                            descriptor,
                            follow_final_symlink=follow_final_symlink,
                            follow_symlinks=follow_symlinks,
                        )
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
            return HeldPath(
                anchor,
                path,
                PurePosixPath("/", *names),
                tuple(components),
                directories[-1],
                follow_final_symlink=follow_final_symlink,
                follow_symlinks=follow_symlinks,
            )
        finally:
            for directory in directories:
                os.close(directory)


class HeldMissingPath:
    """An absent final name relative to a held, existing directory.

    The parent descriptor proves physical placement, not DIRECTORY RW. This
    observation grants no write permission and does not reserve the name.
    """

    def __init__(
        self,
        parent: HeldPath,
        name: str,
        *,
        missing_components: tuple[str, ...] | None = None,
    ) -> None:
        self._parent = parent
        self.name = name
        self.missing_components = (
            (name,) if missing_components is None else missing_components
        )
        if (
            not self.missing_components
            or self.missing_components[-1] != name
            or any(
                part in ("", ".", "..") or "/" in part
                for part in self.missing_components
            )
        ):
            raise ValueError(
                "Missing filesystem route requires canonical relative components"
            )
        self.canonical_path = parent.canonical_path.joinpath(*self.missing_components)
        self.require_current()

    def require_current(self) -> None:
        self._parent.require_current()
        with self._parent._held.borrow() as descriptor:
            try:
                os.stat(
                    self.missing_components[0], dir_fd=descriptor, follow_symlinks=False
                )
            except FileNotFoundError:
                return
            # A dangling symlink is still a collision, never absence.
            raise FileExistsError(self.missing_components[0])

    def close(self) -> None:
        self._parent.close()

    @property
    def alias_paths(self) -> tuple[PurePosixPath, ...]:
        return tuple(
            dict.fromkeys(
                (
                    PurePosixPath(
                        posixpath.normpath(
                            self._parent._requested.rstrip("/")
                            + "/"
                            + "/".join(self.missing_components)
                        )
                    ),
                    *(
                        item.path
                        for item in self._parent._components
                        if item.link is not None
                    ),
                )
            )
        )

    def retain_parent(self) -> HeldParentEntry:
        if len(self.missing_components) != 1:
            raise FileNotFoundError(
                errno.ENOENT,
                "The prospective parent does not exist",
                str(self.canonical_path.parent),
            )
        parent = walk_anchored(self._parent._anchor, self._parent._requested)
        return HeldParentEntry(parent, self.name)

    @contextmanager
    def borrow_parent(self) -> Iterator[tuple[int, str]]:
        if len(self.missing_components) != 1:
            raise FileNotFoundError(
                errno.ENOENT,
                "The prospective parent does not exist",
                str(self.canonical_path.parent),
            )
        with self._parent.borrow_descriptor() as descriptor:
            yield descriptor, self.name

    @contextmanager
    def borrow_existing_parent(self) -> Iterator[int]:
        with self._parent.borrow_descriptor() as descriptor:
            yield descriptor


class HeldParentEntry:
    """A retained parent/name observation, without authority over that directory.

    The caller owns the semantic transition after its authorized name effect.
    Observing that transition does not require the old leaf to still exist.
    """

    def __init__(
        self, parent: HeldPath, name: str, aliases: tuple[_Component, ...] = ()
    ) -> None:
        self._parent = parent
        self.name = name
        self._aliases = aliases

    @property
    def canonical_path(self) -> str:
        return str(self._parent.canonical_path / self.name)

    @contextmanager
    def borrow_parent(self) -> Iterator[tuple[int, str]]:
        for expected in self._aliases:
            alias = walk_anchored(
                self._parent._anchor, str(expected.path), follow_final_symlink=False
            )
            try:
                if not alias._components or alias._components[-1] != expected:
                    raise PermissionError("Filesystem parent alias route changed")
            finally:
                alias.close()
        with self._parent.borrow_descriptor() as descriptor:
            yield descriptor, self.name

    def information(self) -> os.stat_result | None:
        with self.borrow_parent() as (descriptor, name):
            try:
                return os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                return None

    def close(self) -> None:
        self._parent.close()


def prepare_missing_anchored(anchor: HeldDirectoryAnchor, path: str) -> HeldMissingPath:
    """Freeze an absent suffix under its actual existing ancestor; never create it."""
    _absolute(path)
    parent_path, _, name = path.rpartition("/")
    if name in ("", ".", ".."):
        raise ValueError("Prospective target requires one final basename")
    candidate = parent_path or "/"
    missing_components = [name]
    while True:
        try:
            parent = walk_anchored(anchor, candidate)
            break
        except FileNotFoundError:
            if candidate == "/":
                raise
            candidate_path = PurePosixPath(candidate)
            missing_components.insert(0, candidate_path.name)
            candidate = str(candidate_path.parent)
    try:
        if parent._held.identity.kind != stat.S_IFDIR:
            raise NotADirectoryError(parent_path)
        return HeldMissingPath(
            parent, name, missing_components=tuple(missing_components)
        )
    except BaseException:
        parent.close()
        raise


@dataclass(frozen=True)
class FilesystemBindIntent:
    """Launch-owned source identity and its actual backing object anchor."""

    view_root: PurePosixPath
    identity: FilesystemIdentity
    backing: HeldDirectoryAnchor | HeldFileAnchor = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if (
            _absolute(str(self.view_root)) != self.view_root
            or ".." in self.view_root.parts
        ):
            raise ValueError("Filesystem bind view root must be canonical")
        self.backing.require_current()


def pin_constructor_private_tmp(
    observation: BootstrapViewObservation, identity: FilesystemIdentity
) -> FilesystemBindIntent:
    """Pin the constructor's actual private tmpfs before any Task code starts.

    The native launch owner calls this only for its selected bwrap constructor.
    Kernel mount records, namespace identity and Host-source distinction prove
    that the source was born in that owned namespace, rather than Host /tmp.
    """
    platform_view = observation.platform_view
    if (
        sys.platform != "linux"
        or not isinstance(platform_view, LinuxNamespaceView)
        or identity.namespace is not FilesystemNamespace.TASK
        or identity.path != SANDBOX_TEMPORARY_DIRECTORY
    ):
        raise PermissionError("Private temporary source requires its Linux constructor")
    observation.require_current()
    namespace = platform_view.mount_namespace
    expected_namespace = _ObjectIdentity.from_stat(os.fstat(namespace))
    current_namespace = _ObjectIdentity.from_stat(
        os.stat(f"/proc/{observation.sender.pid}/ns/mnt")
    )
    if (
        current_namespace != expected_namespace
        or current_namespace == _ObjectIdentity.from_stat(os.stat("/proc/self/ns/mnt"))
    ):
        raise PermissionError(
            "Private temporary source has no distinct owned namespace"
        )
    root = HeldDirectoryAnchor(observation.root)
    try:
        target = walk_anchored(root, SANDBOX_TEMPORARY_DIRECTORY)
        try:
            with target._held.borrow() as descriptor:
                mount_id = _mount_id(descriptor)
                private_identity = _ObjectIdentity.from_stat(os.fstat(descriptor))
                with open(
                    f"/proc/{observation.sender.pid}/mountinfo", encoding="utf-8"
                ) as mount_information:
                    matching = tuple(
                        line.rstrip("\n").split(" - ", 1)
                        for line in mount_information
                        if line.partition(" ")[0] == str(mount_id)
                    )
                if len(matching) != 1 or len(matching[0]) != 2:
                    raise PermissionError(
                        "Private temporary mount proof is unavailable"
                    )
                placement, filesystem = matching[0]
                fields = placement.split()
                if (
                    len(fields) < 6
                    or fields[3:5] != ["/", SANDBOX_TEMPORARY_DIRECTORY]
                    or filesystem.split()[0] != "tmpfs"
                    or target.canonical_path
                    != PurePosixPath(SANDBOX_TEMPORARY_DIRECTORY)
                    or private_identity.kind != stat.S_IFDIR
                    or private_identity
                    == _ObjectIdentity.from_stat(os.stat(SANDBOX_TEMPORARY_DIRECTORY))
                ):
                    raise PermissionError(
                        "Temporary mount is not the constructor's private source"
                    )
                observation.require_current()
                backing = HeldDirectoryAnchor(descriptor)
        finally:
            target.close()
    finally:
        root.close()
    return FilesystemBindIntent(
        PurePosixPath(SANDBOX_TEMPORARY_DIRECTORY), identity, backing
    )


@dataclass(frozen=True)
class _SealedBind:
    intent: FilesystemBindIntent
    mount_id: int | None


def _backing_entry(
    binding: _SealedBind, path: PurePosixPath
) -> tuple[_ObjectIdentity, str | None]:
    relative = path.relative_to(binding.intent.view_root)
    if isinstance(binding.intent.backing, HeldFileAnchor) and relative.parts:
        raise PermissionError("Exact file binding cannot supply descendants")
    with binding.intent.backing._held.borrow() as root:
        descriptor = os.dup(root)
        try:
            if not relative.parts:
                return _ObjectIdentity.from_stat(os.fstat(descriptor)), None
            for name in relative.parts[:-1]:
                child = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
                os.close(descriptor)
                descriptor = child
            name = relative.parts[-1]
            observed = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            link = (
                os.readlink(name, dir_fd=descriptor)
                if stat.S_ISLNK(observed.st_mode)
                else None
            )
            return _ObjectIdentity.from_stat(observed), link
        finally:
            os.close(descriptor)


def _covering_binding(
    bindings: tuple[_SealedBind, ...], path: PurePosixPath
) -> _SealedBind | None:
    """The first binding, deepest first, at a path or at a directory above it."""

    covering = {path, *path.parents}
    for binding in bindings:
        root = binding.intent.view_root
        if root in covering and (
            root == path or isinstance(binding.intent.backing, HeldDirectoryAnchor)
        ):
            return binding
    return None


class HeldFilesystemTarget:
    def __init__(
        self,
        view: HeldFilesystemView | HostFilesystemResources,
        path: HeldPath,
        identity: FilesystemIdentity,
        extent: FilesystemObjectExtent,
        *,
        storage_profile: SandboxProfile | None = None,
    ) -> None:
        self._view = view
        self._path = path
        self.identity = identity
        self.extent = extent
        self._storage_profile = storage_profile

    @property
    def canonical_path(self) -> str:
        return str(self._path.canonical_path)

    def _requested_identity(self) -> FilesystemIdentity:
        if isinstance(self._view, RetainedFilesystemDirectory):
            return self._view.requested_child_identity(self._path.canonical_path)
        return self._view._sources.object_at(
            Path(posixpath.normpath(self._path._requested))
        ).identity

    def _alias_identities(self) -> tuple[FilesystemIdentity, ...]:
        paths = (
            *(item.path for item in self._path._components if item.link is not None),
        )
        identities = tuple(
            self._view._sources.object_at(Path(str(path))).identity
            for path in paths
            if path != self._path.canonical_path
        )
        inherited = (
            self._view.alias_identities
            if isinstance(self._view, RetainedFilesystemDirectory)
            else ()
        )
        return tuple(dict.fromkeys((*identities, *inherited)))

    def observe_route(self) -> RouteObservation:
        """Verify the whole route once: the only walk a target makes for its use.

        The grant entry point calls this at the admission boundary; every other
        method takes the capability it yields and does not verify again.
        """
        self._view.require_current()
        self._path.require_current()
        self._view._verify(self._path)
        return RouteObservation(
            canonical_path=self.canonical_path,
            identity=self.identity,
            requested_identity=self._requested_identity(),
            alias_identities=self._alias_identities(),
            is_directory=self._path._held.identity.kind == stat.S_IFDIR,
        )

    def retain_parent(self, observation: RouteObservation) -> HeldFilesystemParentEntry:
        if observation.canonical_path != self.canonical_path:
            raise PermissionError("Route observation belongs to another target")
        entry = self._path.retain_parent()
        try:
            return HeldFilesystemParentEntry(
                self._view,
                entry,
                self.identity,
                observation.alias_identities,
                observation.requested_identity,
            )
        except BaseException:
            entry.close()
            raise

    def retain_directory(
        self, observation: RouteObservation
    ) -> RetainedFilesystemDirectory:
        """Retain this directory as a held resource, from its observed route.

        The observation comes from the preparation or admission boundary that
        verified the route; retaining is an acquisition, not an effect.
        """
        if (observation.canonical_path, observation.identity) != (
            self.canonical_path,
            self.identity,
        ):
            raise PermissionError("Route observation belongs to another target")
        return self._retain(observation)

    def _retain(self, observation: RouteObservation) -> RetainedFilesystemDirectory:
        if self._path._held.identity.kind != stat.S_IFDIR:
            raise NotADirectoryError(self.canonical_path)
        return RetainedFilesystemDirectory(self, observation)

    def actual_path(self, route: VerifiedRoute) -> str:
        route.require_for(self)
        canonical = self._path.canonical_path
        source = self._view._binding(canonical).intent
        origin = source.backing.host_origin_path
        return (
            self.canonical_path
            if origin is None
            else str(origin / canonical.relative_to(source.view_root))
        )

    def read_bytes(self, route: VerifiedRoute, *, limit: int) -> bytes:
        route.require_for(self)
        return self._path.read_bytes(limit=limit)

    @contextmanager
    def borrow_descriptor(self, route: VerifiedRoute) -> Iterator[int]:
        """Borrow metadata access; this does not confer read or write authority."""
        route.require_for(self)
        with self._path._held.borrow() as descriptor:
            yield descriptor

    @contextmanager
    def borrow_parent(self, route: VerifiedRoute) -> Iterator[tuple[int, str]]:
        """Borrow the verified physical parent for a caller-authorized name effect."""
        route.require_for(self)
        if self._path.canonical_path == PurePosixPath("/"):
            raise PermissionError("The filesystem root has no mutable parent entry")
        parent = walk_anchored(self._view._root, str(self._path.canonical_path.parent))
        try:
            with parent._held.borrow() as descriptor:
                yield descriptor, self._path.canonical_path.name
        finally:
            parent.close()

    @contextmanager
    def open_descriptor(self, route: VerifiedRoute, flags: int) -> Iterator[int]:
        """Open through the held parent, verifying identity before any byte effect."""
        if flags & (os.O_TRUNC | os.O_CREAT | os.O_EXCL):
            raise ValueError("Existing-object open must not mutate before verification")
        route.require_for(self)
        if self._path.canonical_path == PurePosixPath("/"):
            with self.borrow_descriptor(route) as root:
                descriptor = os.open(
                    ".",
                    flags | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=root,
                )
                try:
                    if (
                        _ObjectIdentity.from_stat(os.fstat(descriptor))
                        != self._path._held.identity
                    ):
                        raise PermissionError("Filesystem root changed during open")
                    yield descriptor
                finally:
                    os.close(descriptor)
            return
        with self.borrow_parent(route) as (parent, name):
            descriptor = os.open(
                name,
                flags | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent,
            )
            try:
                if (
                    _ObjectIdentity.from_stat(os.fstat(descriptor))
                    != self._path._held.identity
                ):
                    raise PermissionError(
                        "Filesystem object changed during authorized open"
                    )
                yield descriptor
            finally:
                os.close(descriptor)

    def discard(self, directory: int) -> None:
        """Remove the entry this lease created, if it still names the same inode.

        Cleanup is its own named boundary: it verifies that the route still names
        the held object and that its parent is the retained `directory`, and it
        resolves no permission, so a task whose authority was revoked can still
        remove the partial file it created.
        """
        self._view.require_current()
        self._path.require_current()
        with self._path._held.borrow() as descriptor:
            reserved = os.fstat(descriptor)
        parent = walk_anchored(self._view._root, str(self._path.canonical_path.parent))
        try:
            with parent._held.borrow() as parent_descriptor:
                left, right = os.fstat(parent_descriptor), os.fstat(directory)
                if (left.st_dev, left.st_ino) != (right.st_dev, right.st_ino):
                    raise PermissionError("Cleanup changed its retained directory")
                name = self._path.canonical_path.name
                current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == (
                    reserved.st_dev,
                    reserved.st_ino,
                ):
                    os.unlink(name, dir_fd=parent_descriptor)
        finally:
            parent.close()

    def close(self) -> None:
        self._path.close()


class HeldProspectiveFilesystemTarget:
    """A mapped missing leaf, never an invented final descriptor or inode."""

    def __init__(
        self,
        view: HeldFilesystemView | HostFilesystemResources,
        path: HeldMissingPath,
        identity: FilesystemIdentity,
        *,
        storage_profile: SandboxProfile | None = None,
    ) -> None:
        self._view = view
        self._path = path
        self.identity = identity
        self._storage_profile = storage_profile

    @property
    def canonical_path(self) -> str:
        return str(self._path.canonical_path)

    def _requested_identity(self) -> FilesystemIdentity:
        if isinstance(self._view, RetainedFilesystemDirectory):
            return self._view.requested_child_identity(self._path.canonical_path)
        requested = (
            self._path._parent._requested.rstrip("/")
            + "/"
            + "/".join(self._path.missing_components)
        )
        return self._view._sources.object_at(
            Path(posixpath.normpath(requested))
        ).identity

    @property
    def missing_components(self) -> tuple[str, ...]:
        return self._path.missing_components

    def _alias_identities(self) -> tuple[FilesystemIdentity, ...]:
        parent = self._path._parent
        paths = (*(item.path for item in parent._components if item.link is not None),)
        identities = tuple(
            self._view._sources.object_at(Path(str(path))).identity
            for path in paths
            if path != self._path.canonical_path
        )
        inherited = (
            self._view.alias_identities
            if isinstance(self._view, RetainedFilesystemDirectory)
            else ()
        )
        return tuple(dict.fromkeys((*identities, *inherited)))

    def observe_route(self) -> RouteObservation:
        """Verify the route to the missing leaf once; see `HeldFilesystemTarget`."""
        self._view.require_current()
        self._path.require_current()
        self._view._verify(self._path._parent)
        if self._view._binding(self._path.canonical_path) is not self._view._binding(
            self._path._parent.canonical_path
        ):
            raise PermissionError("Prospective leaf changed its source binding")
        return RouteObservation(
            canonical_path=self.canonical_path,
            identity=self.identity,
            requested_identity=self._requested_identity(),
            alias_identities=self._alias_identities(),
            is_directory=False,
        )

    def missing_ancestor_requirements(
        self, observation: RouteObservation
    ) -> tuple[
        tuple[FilesystemIdentity, FilesystemIdentity, tuple[FilesystemIdentity, ...]],
        ...,
    ]:
        if observation.canonical_path != self.canonical_path:
            raise PermissionError("Route observation belongs to another target")
        aliases = observation.alias_identities
        parent = self._path._parent
        return tuple(
            (
                self._view._sources.object_at(
                    Path(
                        str(
                            parent.canonical_path.joinpath(
                                *self._path.missing_components[:index]
                            )
                        )
                    )
                ).identity,
                self._view._sources.object_at(
                    Path(
                        posixpath.normpath(
                            parent._requested.rstrip("/")
                            + "/"
                            + "/".join(self._path.missing_components[:index])
                        )
                    )
                ).identity,
                aliases,
            )
            for index in range(1, len(self._path.missing_components))
        )

    @contextmanager
    def borrow_existing_parent(self, route: VerifiedRoute) -> Iterator[int]:
        route.require_for(self)
        with self._path.borrow_existing_parent() as descriptor:
            yield descriptor

    def retain_parent(self, observation: RouteObservation) -> HeldFilesystemParentEntry:
        if observation.canonical_path != self.canonical_path:
            raise PermissionError("Route observation belongs to another target")
        entry = self._path.retain_parent()
        try:
            return HeldFilesystemParentEntry(
                self._view,
                entry,
                self.identity,
                observation.alias_identities,
                observation.requested_identity,
            )
        except BaseException:
            entry.close()
            raise

    def close(self) -> None:
        self._path.close()

    @contextmanager
    def borrow_parent(self, route: VerifiedRoute) -> Iterator[tuple[int, str]]:
        """Borrow only the pinned absent name, without granting parent authority."""
        route.require_for(self)
        with self._path.borrow_parent() as entry:
            yield entry

    @contextmanager
    def create_descriptor(
        self, route: VerifiedRoute, flags: int, mode: int = 0o600
    ) -> Iterator[int]:
        """Exclusively create the authorized leaf without following a raced link."""
        with self.borrow_parent(route) as (parent, name):
            descriptor = os.open(
                name,
                flags | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                mode,
                dir_fd=parent,
            )
            try:
                yield descriptor
            finally:
                os.close(descriptor)

    def finish_creation(
        self, route: VerifiedRoute, descriptor: int
    ) -> HeldFilesystemTarget:
        """Transfer an exclusively created inode into the same pinned route."""
        route.require_for(self)
        if len(self._path.missing_components) != 1:
            raise FileNotFoundError(
                errno.ENOENT,
                "The prospective parent does not exist",
                str(self._path.canonical_path.parent),
            )
        requested = self._path._parent._requested.rstrip("/") + "/" + self._path.name
        target = self._view.prepare_target(requested, FilesystemObjectExtent.EXACT)
        try:
            if target._path._held.identity != _ObjectIdentity.from_stat(
                os.fstat(descriptor)
            ):
                raise PermissionError(
                    "Created entry no longer names its acquired inode"
                )
            return target
        except BaseException:
            target.close()
            raise


class HeldFilesystemView:
    """Native observation joined to explicit launch-owned binding intent.

    Construction verifies kernel objects, not the provenance of caller-supplied
    intents. Only the native launch owner may supply those intents and ACK.
    """

    _observation: BootstrapViewObservation
    _root: HeldDirectoryAnchor
    _bindings: tuple[_SealedBind, ...]
    _sources: FilesystemSourceRegistry

    def __init__(
        self,
        observation: BootstrapViewObservation,
        intents: tuple[FilesystemBindIntent, ...],
        ownership: tuple[PermissionRequirement, ...] = (),
        origin_intents: tuple[FilesystemBindIntent, ...] | None = None,
        profile: SandboxProfile | None = None,
    ) -> None:
        if sys.platform not in ("linux", "darwin"):
            raise RuntimeError("Native filesystem view requires Linux or macOS")
        observation.require_current()
        platform_view = observation.platform_view
        if (
            sys.platform == "linux"
            and not isinstance(platform_view, LinuxNamespaceView)
        ) or (
            sys.platform == "darwin" and not isinstance(platform_view, MacOSHostView)
        ):
            raise PermissionError("Bootstrap observation belongs to another platform")
        if not intents:
            raise ValueError("Native filesystem view requires actual source bindings")
        if len({intent.view_root for intent in intents}) != len(intents):
            raise ValueError("Filesystem bind view roots must be unique")
        self._observation = observation
        self.ownership = ownership
        self.source_origins = intents if origin_intents is None else origin_intents
        self._intent_sources = FilesystemSourceRegistry(
            instance_id=intents[0].identity.instance_id,
            bindings=tuple(
                FilesystemSourceBinding(
                    native_root=Path(str(item.view_root)), identity=item.identity
                )
                for item in self.source_origins
            ),
        )
        self._profile = profile
        self._host_resources: HostFilesystemResources | None = None
        self._host_resources_lock = RLock()
        self._source_owner: NativeFilesystemSourceLease | None = None
        self._code_run_sources: CodeRunSources | None = None
        self._sources = FilesystemSourceRegistry(
            instance_id=intents[0].identity.instance_id,
            bindings=tuple(
                FilesystemSourceBinding(
                    native_root=Path(str(intent.view_root)), identity=intent.identity
                )
                for intent in intents
            ),
        )
        self._root = HeldDirectoryAnchor(observation.root)
        bindings: list[_SealedBind] = []
        try:
            for intent in intents:
                intent.backing.require_current()
                target = walk_anchored(self._root, str(intent.view_root))
                try:
                    if (
                        target.canonical_path != intent.view_root
                        or target._held.identity != intent.backing._held.identity
                    ):
                        raise PermissionError(
                            "Filesystem bind does not match its held backing"
                        )
                    with target._held.borrow() as descriptor:
                        mount_id = _mount_id(descriptor)
                    if mount_id is None and sys.platform == "linux":
                        raise PermissionError(
                            "Filesystem bind mount observation unavailable"
                        )
                    bindings.append(_SealedBind(intent, mount_id))
                finally:
                    target.close()
            self._bindings = tuple(
                sorted(
                    bindings,
                    key=lambda item: len(item.intent.view_root.parts),
                    reverse=True,
                )
            )
            self.require_current()
            self._require_bindings_current()
        except BaseException:
            self._root.close()
            raise

    def _binding(self, path: PurePosixPath) -> _SealedBind:
        binding = _covering_binding(self._bindings, path)
        if binding is not None:
            return binding
        raise PermissionError("Filesystem target has no explicit source binding")

    def _verify(self, target: HeldPath) -> None:
        self._binding(target.canonical_path).intent.backing.require_current()
        for component in target._components:
            try:
                binding = self._binding(component.path)
            except PermissionError:
                # Synthetic ancestors are traversal only, never source targets.
                if any(
                    item.intent.view_root.is_relative_to(component.path)
                    for item in self._bindings
                ):
                    continue
                raise
            binding.intent.backing.require_current()
            identity, link = _backing_entry(binding, component.path)
            if (
                identity != component.identity
                or link != component.link
                or component.mount_id != binding.mount_id
            ):
                # A deeper binding beneath a replaced tree (the private /tmp)
                # makes its ancestors there synthetic: bwrap creates them in
                # the replacing mount to place that binding. They are traversal
                # only, as without any covering binding; the deeper binding and
                # the target are still verified against their own sources.
                if any(
                    item.intent.view_root != component.path
                    and item.intent.view_root.is_relative_to(component.path)
                    for item in self._bindings
                ):
                    continue
                raise PermissionError(
                    "Filesystem component is outside its pinned binding"
                )

    def require_current(self) -> None:
        self._observation.require_current()
        self._root.require_current()

    def _require_bindings_current(self) -> None:
        """Seal every initial binding; later targets recheck only their sources."""
        for binding in self._bindings:
            binding.intent.backing.require_current()
            target = walk_anchored(self._root, str(binding.intent.view_root))
            try:
                with target._held.borrow() as descriptor:
                    if (
                        target.canonical_path != binding.intent.view_root
                        or target._held.identity
                        != binding.intent.backing._held.identity
                        or _mount_id(descriptor) != binding.mount_id
                    ):
                        raise PermissionError("Filesystem bind observation changed")
            finally:
                target.close()

    def prepare_target(
        self,
        path: str,
        extent: FilesystemObjectExtent,
        *,
        follow_final_symlink: bool = True,
    ) -> HeldFilesystemTarget:
        self.require_current()
        target = walk_anchored(
            self._root, path, follow_final_symlink=follow_final_symlink
        )
        try:
            self._verify(target)
            if (
                extent is FilesystemObjectExtent.DIRECTORY
                and target._held.identity.kind != stat.S_IFDIR
            ):
                raise NotADirectoryError(path)
            identity = self._sources.object_at(
                Path(str(target.canonical_path)), extent=extent
            ).identity
            return HeldFilesystemTarget(self, target, identity, extent)
        except BaseException:
            target.close()
            raise

    def prepare_creation(self, path: str) -> HeldProspectiveFilesystemTarget:
        """Prepare exact FILE identity only; the caller still owes sole RW auth.

        An authorized sink uses the held parent and exclusive/no-follow
        creation. This observation never grants DIRECTORY authority and never
        justifies reopening a logical Host path.
        """
        self.require_current()
        missing = prepare_missing_anchored(self._root, path)
        try:
            self._verify(missing._parent)
            binding = self._binding(missing._parent.canonical_path)
            if not isinstance(binding.intent.backing, HeldDirectoryAnchor):
                raise NotADirectoryError(str(missing._parent.canonical_path))
            if self._binding(missing.canonical_path) is not binding:
                raise PermissionError("Prospective leaf has a different source binding")
            identity = self._sources.object_at(
                Path(str(missing.canonical_path))
            ).identity
            target = HeldProspectiveFilesystemTarget(self, missing, identity)
            return target
        except BaseException:
            missing.close()
            raise

    def close(self) -> None:
        with self._host_resources_lock:
            if self._host_resources is not None:
                self._host_resources.close()
        if self._source_owner is not None:
            self._source_owner.release()
            self._source_owner = None
        if self._code_run_sources is not None:
            self._code_run_sources.end()
        self._root.close()

    async def aclose(self) -> None:
        owner = self._source_owner
        code_runs = self._code_run_sources
        self.close()
        if owner is not None:
            await owner.settle_if_closed()
        if code_runs is not None:
            await code_runs.settle()

    @property
    def code_run_sources(self) -> CodeRunSources | None:
        """The constructor source this view's CodeRuns hold, when it was sealed."""
        return self._code_run_sources

    def seal_code_run_sources(
        self,
        *,
        context_id: ContextId,
        owner_loop: asyncio.AbstractEventLoop | None = None,
        namespace_owner: NativeNamespaceClaim | None = None,
    ) -> CodeRunSources:
        """Seal the source for native CodeRuns before ACK, as a Run's is sealed."""
        if self._source_owner is not None or self._code_run_sources is not None:
            raise PermissionError("The constructor source owner is already sealed")
        if owner_loop is None:
            owner_loop = asyncio.get_running_loop()
        self._require_bindings_current()
        self._code_run_sources = CodeRunSources(
            CodeRunSourceLease(
                self,
                context_id=context_id,
                owner_loop=owner_loop,
                namespace_owner=namespace_owner,
            )
        )
        return self._code_run_sources

    def seal_source_owner(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        owner_loop: asyncio.AbstractEventLoop | None = None,
        namespace_owner: NativeNamespaceClaim | None = None,
    ) -> None:
        """Seal the source before ACK, using the caller's loop unless supplied."""
        if self._source_owner is not None:
            raise PermissionError("The constructor source owner is already sealed")
        if owner_loop is None:
            owner_loop = asyncio.get_running_loop()
        self._require_bindings_current()
        self._source_owner = NativeFilesystemSourceLease(
            self,
            context_id=context_id,
            run_id=run_id,
            owner_loop=owner_loop,
            namespace_owner=namespace_owner,
        )

    @property
    def host_resources(self) -> HostFilesystemResources:
        with self._host_resources_lock:
            self._observation.require_current()
            self._root.require_current()
            if self._host_resources is None:
                self._host_resources = HostFilesystemResources(self)
            return self._host_resources


class _FilesystemSourceObservation(Protocol):
    def require_current(self) -> None: ...


class _OwnedHostObservation:
    def __init__(self) -> None:
        identity = capture_process_identity(os.getpid())
        if identity is None:
            raise PermissionError("Host resource owner has no kernel process identity")
        self._identity = identity

    def require_current(self) -> None:
        if capture_process_identity(os.getpid()) != self._identity:
            raise PermissionError("Host resource owner process changed")


class UnpublishedHostStorageError(PermissionError):
    """The selected native view does not publish this Host storage to Agent I/O."""


def require_published_storage(
    profile: SandboxProfile,
    requested: str,
    paths: tuple[str, ...],
    *,
    is_write: bool,
) -> None:
    for path in paths:
        normalized = posixpath.normpath(path)
        excluded = sandbox_profile_excludes_path(
            profile, path=normalized, op="write" if is_write else "read"
        )
        if excluded and not is_write and profile.file_grants:
            # A compiler-proved exact source can clip native mount scoping,
            # never a hard Host-storage exclusion. This is placement only:
            # current effect authorization still runs after source preparation.
            hard_storage = profile.model_copy(
                update={"file_scoped_roots": (), "file_scoped_grants": ()}
            )
            if not sandbox_profile_excludes_path(
                hard_storage, path=normalized, op="read"
            ):
                excluded = not any(
                    grant.covers(normalized) for grant in profile.file_grants
                )
        if excluded or (is_write and sandbox_profile_write_veto(profile, normalized)):
            raise UnpublishedHostStorageError(
                errno.EACCES,
                "Host storage is not published to Agent file I/O",
                requested,
            )


class HostFilesystemResources:
    """The existing Host file service's actual resources, not a Task view proof.

    Selecting this service requests Host-backed I/O. Its root descriptor proves
    source placement only; the caller still resolves every effect through the
    same current permission policy. No failed native lookup selects this service.
    """

    _observation: _FilesystemSourceObservation

    def __init__(
        self,
        native: HeldFilesystemView | None,
        *,
        instance_id: InstanceId | None = None,
        origin_intents: tuple[FilesystemBindIntent, ...] = (),
        storage_profile: SandboxProfile | None = None,
    ) -> None:
        if native is None:
            if instance_id is None:
                raise ValueError(
                    "Independent Host resources require their actual Instance"
                )
            observation: _FilesystemSourceObservation = _OwnedHostObservation()
            origins = origin_intents
            ownership: tuple[PermissionRequirement, ...] = ()
            actual_instance = instance_id
        else:
            observation = native._observation
            origins = native.source_origins
            ownership = native.ownership
            actual_instance = native._sources.instance_id
        observation.require_current()
        descriptor = os.open(
            "/", getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC
        )
        try:
            self._root = HeldDirectoryAnchor(descriptor, host_root=True)
        finally:
            os.close(descriptor)
        self._native = native
        self._storage_profile = storage_profile if native is None else native._profile
        self._observation = observation
        self.ownership = ownership
        host_identity = FilesystemIdentity(
            instance_id=actual_instance,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path="/",
        )
        intents = [FilesystemBindIntent(PurePosixPath("/"), host_identity, self._root)]
        try:
            ordered_origins = sorted(
                origins,
                key=lambda item: len(item.backing.host_origin_path.parts)
                if item.backing.host_origin_path is not None
                else 0,
            )
            for origin in ordered_origins:
                host_path = origin.backing.host_origin_path
                if host_path is None:
                    continue
                covering = next(
                    (
                        item
                        for item in reversed(intents)
                        if host_path.is_relative_to(item.view_root)
                    ),
                    None,
                )
                if (
                    covering is not None
                    and covering.identity.model_copy(
                        update={
                            "path": str(
                                PurePosixPath(covering.identity.path)
                                / host_path.relative_to(covering.view_root)
                            )
                        }
                    )
                    == origin.identity
                ):
                    continue
                origin.backing.require_current()
                physical = walk_anchored(self._root, str(host_path))
                try:
                    if physical._held.identity != origin.backing._held.identity:
                        raise PermissionError(
                            "Host service source differs from its constructor origin"
                        )
                finally:
                    physical.close()
                if (
                    origin.identity.namespace is FilesystemNamespace.HOST
                    and origin.identity.path != str(host_path)
                ):
                    raise PermissionError(
                        "Host source identity differs from its physical origin"
                    )
                if any(item.view_root == host_path for item in intents):
                    raise PermissionError(
                        "Host service constructor origins are ambiguous"
                    )
                intents.append(
                    FilesystemBindIntent(host_path, origin.identity, origin.backing)
                )
            self._bindings = tuple(
                _SealedBind(intent, _mount_id_from_anchor(intent.backing))
                for intent in sorted(
                    intents, key=lambda item: len(item.view_root.parts), reverse=True
                )
            )
            self._sources = FilesystemSourceRegistry(
                instance_id=host_identity.instance_id,
                bindings=tuple(
                    FilesystemSourceBinding(
                        native_root=Path(str(intent.view_root)),
                        identity=intent.identity,
                    )
                    for intent in intents
                ),
            )
        except BaseException:
            self._root.close()
            raise

    def require_current(self) -> None:
        self._observation.require_current()
        self._root.require_current()

    def _binding(self, path: PurePosixPath) -> _SealedBind:
        binding = _covering_binding(self._bindings, path)
        if binding is not None:
            return binding
        raise PermissionError("Host service target has no constructor source")

    def _verify(self, target: HeldPath) -> None:
        for component in target._components:
            binding = self._binding(component.path)
            binding.intent.backing.require_current()
            identity, link = _backing_entry(binding, component.path)
            if identity != component.identity or link != component.link:
                raise PermissionError("Host service target left its held source")
            if binding.intent.identity.namespace is FilesystemNamespace.TASK and (
                component.mount_id != binding.mount_id
                or component.identity.device
                != binding.intent.backing._held.identity.device
            ):
                raise PermissionError(
                    "A constructor Task source acquired an unknown mount"
                )

    def _uses_native_home(
        self,
        path: str,
        *,
        is_write: bool,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None = None,
    ) -> bool:
        native = self._native
        if native is None:
            return False
        profile = native._profile
        if (
            profile is None
            or profile.process_home is None
            or not PurePosixPath(path).is_relative_to(profile.process_home.host_home)
        ):
            return False
        if proposal_veto is not None:
            proposal_veto(
                native._intent_sources.object_at(
                    Path(posixpath.normpath(path))
                ).identity,
                FilesystemObjectExtent.EXACT,
            )
        if is_write:
            return True

        def exists(candidate: str) -> os.stat_result | None:
            try:
                entry = walk_anchored(
                    native._root, candidate, follow_final_symlink=False
                )
            except FileNotFoundError:
                return None
            try:
                with entry.borrow_descriptor() as descriptor:
                    return os.fstat(descriptor)
            finally:
                entry.close()

        if process_home_has_host_lower(profile):
            if sandbox_profile_excludes_path(profile, path=path, op="read") or any(
                boundary.refuses(path) for boundary in profile.file_refusals
            ):
                # The process sees a mask, not the Host source. Select the
                # existing Host publication/permission path before any open.
                return False
            home = profile.process_home
            if home is None:
                raise AssertionError("A Host lower requires its recorded home")
            upper_route = walk_anchored(self._root, home.upper, follow_symlinks=False)
            try:
                with upper_route.borrow_descriptor() as descriptor:
                    upper = HeldDirectoryAnchor(descriptor)
                try:
                    relative = PurePosixPath(path).relative_to(home.host_home)

                    def upper_exists(candidate: PurePosixPath) -> bool:
                        try:
                            entry = walk_anchored(
                                upper,
                                str(PurePosixPath("/") / candidate),
                                follow_symlinks=False,
                            )
                        except FileNotFoundError:
                            return False
                        except OSError as error:
                            if error.errno == errno.ELOOP:
                                # An actual upper link remains on the Task
                                # view; never follow it as a Host authority.
                                return True
                            raise
                        entry.close()
                        return True

                    if upper_exists(relative):
                        return True
                    if exists(path) is not None:
                        # Visible bytes without an upper entry came from the
                        # Host lower, not from a TASK-shaped source name.
                        return False
                    for parent in relative.parents:
                        if parent == PurePosixPath("."):
                            break
                        if upper_exists(parent):
                            # A miss inside owned upper state stays native.
                            return True
                    return False
                finally:
                    upper.close()
            finally:
                upper_route.close()
        return not private_home_read_crosses(profile, path, exists=exists)

    def _require_storage_boundary(
        self,
        requested: str,
        paths: tuple[str, ...],
        *,
        is_write: bool,
        storage_profile: SandboxProfile | None = None,
    ) -> None:
        profile = self._storage_profile if storage_profile is None else storage_profile
        if profile is None:
            return
        require_published_storage(profile, requested, paths, is_write=is_write)

    def _uses_constructor_source(
        self,
        path: str,
        *,
        is_write: bool,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None,
    ) -> bool:
        if self._uses_native_home(path, is_write=is_write, proposal_veto=proposal_veto):
            return True
        native = self._native
        if native is None:
            return False
        normalized = _absolute(posixpath.normpath(path))
        profile = native._profile
        home = None if profile is None else profile.process_home
        if home is not None and normalized.is_relative_to(
            PurePosixPath(home.host_home)
        ):
            # The explicit private-home layering above selected its Host read
            # service. A surrounding born tmp mount must not override it.
            return False
        candidates = tuple(
            intent
            for intent in native.source_origins
            if normalized == intent.view_root
            or (
                isinstance(intent.backing, HeldDirectoryAnchor)
                and normalized.is_relative_to(intent.view_root)
            )
        )
        selected = (
            max(candidates, key=lambda intent: len(intent.view_root.parts))
            if candidates
            else None
        )
        if (
            selected is None
            or selected.identity.namespace is not FilesystemNamespace.TASK
            or selected.backing.host_origin_path is not None
        ):
            return False
        if proposal_veto is not None:
            proposal_veto(
                native._intent_sources.object_at(Path(str(normalized))).identity,
                FilesystemObjectExtent.EXACT,
            )
        # A constructor-born placement has no implicit Host lower layer.
        # Absence is an absence in this source, never a new namespace choice.
        return True

    def _check_native_storage(
        self,
        target: HeldFilesystemTarget | HeldProspectiveFilesystemTarget,
        path: str,
        *,
        is_write: bool,
        storage_profile: SandboxProfile | None = None,
    ) -> None:
        binding = target._view._binding(PurePosixPath(target.canonical_path))
        origin = binding.intent.backing.host_origin_path
        if origin is not None:
            actual = str(
                origin
                / PurePosixPath(target.canonical_path).relative_to(
                    binding.intent.view_root
                )
            )
            self._require_storage_boundary(
                path, (path, actual), is_write=is_write, storage_profile=storage_profile
            )

    def prepare_target(
        self,
        path: str,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        *,
        follow_final_symlink: bool = True,
        is_write: bool = False,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None = None,
        storage_profile: SandboxProfile | None = None,
    ) -> HeldFilesystemTarget:
        self.require_current()
        if self._uses_constructor_source(
            path,
            is_write=is_write,
            proposal_veto=proposal_veto,
        ):
            if self._native is None:
                raise PermissionError("Host service has no native home source")
            if proposal_veto is not None:
                proposal_veto(
                    self._native._intent_sources.object_at(
                        Path(posixpath.normpath(path))
                    ).identity,
                    extent,
                )
            target = self._native.prepare_target(
                path, extent, follow_final_symlink=follow_final_symlink
            )
            try:
                self._check_native_storage(
                    target, path, is_write=is_write, storage_profile=storage_profile
                )
                target._storage_profile = storage_profile
                return target
            except BaseException:
                target.close()
                raise
        return self.prepare_host_target(
            path,
            extent,
            follow_final_symlink=follow_final_symlink,
            is_write=is_write,
            proposal_veto=proposal_veto,
            storage_profile=storage_profile,
        )

    def prepare_host_target(
        self,
        path: str,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        *,
        follow_final_symlink: bool = True,
        is_write: bool = False,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None = None,
        storage_profile: SandboxProfile | None = None,
    ) -> HeldFilesystemTarget:
        self.require_current()
        self._require_storage_boundary(
            path, (path,), is_write=is_write, storage_profile=storage_profile
        )
        if proposal_veto is not None:
            proposal_veto(
                self._sources.object_at(Path(posixpath.normpath(path))).identity, extent
            )
        target = walk_anchored(
            self._root, path, follow_final_symlink=follow_final_symlink
        )
        try:
            self._verify(target)
            self._require_storage_boundary(
                path,
                (
                    str(target.canonical_path),
                    *(str(item) for item in target.alias_paths),
                ),
                is_write=is_write,
                storage_profile=storage_profile,
            )
            if (
                extent is FilesystemObjectExtent.DIRECTORY
                and target._held.identity.kind != stat.S_IFDIR
            ):
                raise NotADirectoryError(path)
            identity = self._sources.object_at(
                Path(str(target.canonical_path)), extent=extent
            ).identity
            return HeldFilesystemTarget(
                self, target, identity, extent, storage_profile=storage_profile
            )
        except BaseException:
            target.close()
            raise

    def prepare_creation(
        self,
        path: str,
        /,
        *,
        is_write: bool = True,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None = None,
        storage_profile: SandboxProfile | None = None,
    ) -> HeldProspectiveFilesystemTarget:
        self.require_current()
        if self._uses_constructor_source(
            path,
            is_write=is_write,
            proposal_veto=proposal_veto,
        ):
            if self._native is None:
                raise PermissionError("Host service has no native home source")
            target = self._native.prepare_creation(path)
            try:
                self._check_native_storage(
                    target, path, is_write=is_write, storage_profile=storage_profile
                )
                target._storage_profile = storage_profile
                return target
            except BaseException:
                target.close()
                raise
        return self.prepare_host_creation(
            path,
            is_write=is_write,
            proposal_veto=proposal_veto,
            storage_profile=storage_profile,
        )

    def prepare_host_creation(
        self,
        path: str,
        *,
        is_write: bool = True,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None = None,
        storage_profile: SandboxProfile | None = None,
    ) -> HeldProspectiveFilesystemTarget:
        self.require_current()
        self._require_storage_boundary(
            path, (path,), is_write=is_write, storage_profile=storage_profile
        )
        if proposal_veto is not None:
            proposal_veto(
                self._sources.object_at(Path(posixpath.normpath(path))).identity,
                FilesystemObjectExtent.EXACT,
            )
        missing = prepare_missing_anchored(self._root, path)
        try:
            self._verify(missing._parent)
            self._require_storage_boundary(
                path,
                (
                    str(missing.canonical_path),
                    *(str(item) for item in missing.alias_paths),
                ),
                is_write=is_write,
                storage_profile=storage_profile,
            )
            identity = self._sources.object_at(
                Path(str(missing.canonical_path))
            ).identity
            return HeldProspectiveFilesystemTarget(
                self, missing, identity, storage_profile=storage_profile
            )
        except BaseException:
            missing.close()
            raise

    def close(self) -> None:
        self._root.close()


def _mount_id_from_anchor(anchor: HeldDirectoryAnchor | HeldFileAnchor) -> int | None:
    with anchor._held.borrow() as descriptor:
        return _mount_id(descriptor)


class _RetainedDirectoryObservation:
    def __init__(self, directory: RetainedFilesystemDirectory) -> None:
        self._directory = directory

    def require_current(self) -> None:
        self._directory.require_current()


class NativeNamespaceClaim(Protocol):
    def retain(self) -> Self: ...
    def close(self) -> None: ...
    async def release(self) -> None: ...


class NativeFilesystemSourceLease:
    """Actual constructor view resources, independently owned of its process.

    The launch owner seals this before ACK using the authenticated constructor
    export and verified source forest. Retention copies no permission result
    and does not depend on the later Python process remaining alive.
    """

    def __init__(
        self,
        view: HeldFilesystemView,
        *,
        context_id: ContextId,
        run_id: RunId,
        owner_loop: asyncio.AbstractEventLoop,
        namespace_owner: NativeNamespaceClaim | None,
    ) -> None:
        view.require_current()
        self.context_id = context_id
        self.run_id = run_id
        self.sources = view._sources
        self._lock = RLock()
        self._references = 1
        self._loop = owner_loop
        self._disposal: asyncio.Task[None] | None = None
        self._anchors: list[HeldDirectoryAnchor | HeldFileAnchor] = []
        self._namespaces: list[_HeldDescriptor] = []
        self._namespace_claim: NativeNamespaceClaim | None = None
        self.root = HeldDirectoryAnchor(view._observation.root)
        self._anchors.append(self.root)
        try:
            if namespace_owner is not None:
                self._namespace_claim = namespace_owner.retain()
            for descriptor in (
                view._observation.user_namespace,
                view._observation.mount_namespace,
            ):
                if descriptor is not None:
                    self._namespaces.append(_HeldDescriptor(descriptor))
            descriptor = os.open(
                "/", getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC
            )
            try:
                host = HeldDirectoryAnchor(descriptor, host_root=True)
            finally:
                os.close(descriptor)
            self._anchors.append(host)
            bindings: list[_SealedBind] = []
            for binding in view._bindings:
                original = binding.intent.backing
                original.require_current()
                origin = original.host_origin_path
                route = None if origin is None else walk_anchored(host, str(origin))
                try:
                    with original._held.borrow() as descriptor:
                        if (
                            route is not None
                            and route._held.identity != original._held.identity
                        ):
                            raise PermissionError(
                                "Source origin changed during retention"
                            )
                        backing = (
                            HeldDirectoryAnchor(descriptor, route=route)
                            if isinstance(original, HeldDirectoryAnchor)
                            else HeldFileAnchor(descriptor, route=route)
                        )
                except BaseException:
                    if route is not None:
                        route.close()
                    raise
                self._anchors.append(backing)
                bindings.append(
                    _SealedBind(
                        FilesystemBindIntent(
                            binding.intent.view_root, binding.intent.identity, backing
                        ),
                        binding.mount_id,
                    )
                )
            self.bindings = tuple(bindings)
            self.require_current()
        except BaseException:
            self._references = 0
            self._destroy_descriptors()
            if self._namespace_claim is not None:
                self._namespace_claim.close()
            raise

    def retain(self) -> Self:
        with self._lock:
            self.require_current()
            self._references += 1
            return self

    def require_current(self) -> None:
        with self._lock:
            if self._references <= 0:
                raise NativeFilesystemViewUnavailable("The source resource has ended")
            self.root.require_current()
            for namespace in self._namespaces:
                with namespace.borrow():
                    pass

    def release(self) -> None:
        with self._lock:
            if self._references <= 0:
                return
            self._references -= 1
            if self._references:
                return
            self._loop.call_soon_threadsafe(self._start_disposal)

    def _start_disposal(self) -> None:
        with self._lock:
            if self._disposal is None:
                self._disposal = self._loop.create_task(
                    self._dispose(),
                    name=f"native-source-close:{self.context_id}:{self.run_id}",
                )
                self._disposal.add_done_callback(self._observe_disposal)

    @staticmethod
    def _observe_disposal(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    def _destroy_descriptors(self) -> None:
        with ExitStack() as release:
            for namespace in self._namespaces:
                release.callback(namespace.close)
            for anchor in self._anchors:
                release.callback(anchor.close)

    async def _dispose(self) -> None:
        # The last namespace/root close can unmount a large tree. Its source
        # owner retains this task; process and Context cleanup join it below.
        worker = self._loop.run_in_executor(None, self._destroy_descriptors)
        try:
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                await asyncio.shield(worker)
                raise
        finally:
            if self._namespace_claim is not None:
                self._namespace_claim.close()
                await self._namespace_claim.release()

    async def settle_if_closed(self) -> bool:
        with self._lock:
            if self._references:
                return False
            self._start_disposal()
            disposal = self._disposal
        if disposal is None:
            raise RuntimeError("Native source destruction has no owner")
        await asyncio.shield(disposal)
        return True


class RetainedFilesystemDirectory(HostFilesystemResources):
    """An independently owned, source-bound directory for an admitted effect.

    Retention carries physical resource evidence only. Watches and native
    Operations retain their own canonical admission and current-policy checks.
    """

    def __init__(
        self, target: HeldFilesystemTarget, observation: RouteObservation
    ) -> None:
        self._native = None
        binding = target._view._binding(target._path.canonical_path)
        origin = binding.intent.backing.host_origin_path
        source_root = binding.intent.backing._host_root_anchor()
        self._native_owner: RetainedSourceOwner | None = None
        namespace_view = (
            isinstance(target._view, HeldFilesystemView)
            and isinstance(target._view._observation.platform_view, LinuxNamespaceView)
        ) or (
            isinstance(target._view, RetainedFilesystemDirectory)
            and target._view._native_owner is not None
        )
        if origin is None or source_root is None or namespace_view:
            owner = _retain_source_owner(target._view)
            self._native_owner = owner
            source_root = owner.root
            self._host_path: Path | None = None
            self.source_path = Path(str(target._path.canonical_path))
        else:
            self._host_path = Path(
                str(
                    origin
                    / target._path.canonical_path.relative_to(binding.intent.view_root)
                )
            )
            self.source_path = self._host_path
        self.identity = target.identity
        self.requested_identity = observation.requested_identity
        self.alias_identities = observation.alias_identities
        self.canonical_path = target.canonical_path
        host_origin = target._path._anchor.host_origin_path
        self._requested_host_path = (
            None
            if host_origin is None
            else host_origin / _absolute(target._path._requested).relative_to("/")
        )
        self.ownership = target._view.ownership
        self._storage_profile = target._storage_profile
        if self._storage_profile is None:
            self._storage_profile = (
                target._view._profile
                if isinstance(target._view, HeldFilesystemView)
                else target._view._storage_profile
            )
        self._alias_routes: list[HeldPath] = []
        self._owned_anchors: list[HeldDirectoryAnchor | HeldFileAnchor] = []
        try:
            with source_root._held.borrow() as descriptor:
                self._root = HeldDirectoryAnchor(
                    descriptor, host_root=self._native_owner is None
                )
        except BaseException:
            if self._native_owner is not None:
                self._native_owner.release()
            raise
        directory: HeldDirectoryAnchor | None = None
        try:
            route = walk_anchored(self._root, str(self.source_path))
            try:
                if route._held.identity != target._path._held.identity:
                    raise PermissionError(
                        "Retained directory differs from its selected source"
                    )
                with route._held.borrow() as descriptor:
                    directory = HeldDirectoryAnchor(descriptor, route=route)
                    self._directory = directory
            except BaseException:
                route.close()
                raise
            for component in target._path._components:
                if component.link is None:
                    continue
                actual = (
                    origin / component.path.relative_to(binding.intent.view_root)
                    if self._native_owner is None
                    and origin is not None
                    and component.path.is_relative_to(binding.intent.view_root)
                    else component.path
                )
                alias = walk_anchored(
                    self._root, str(actual), follow_final_symlink=False
                )
                try:
                    with alias.borrow_descriptor() as descriptor:
                        if (
                            _ObjectIdentity.from_stat(os.fstat(descriptor))
                            != component.identity
                            or not alias._components
                            or alias._components[-1].link != component.link
                        ):
                            raise PermissionError(
                                "Retained directory alias differs from its source"
                            )
                except BaseException:
                    alias.close()
                    raise
                self._alias_routes.append(alias)
            if self._native_owner is None:
                intent = FilesystemBindIntent(
                    PurePosixPath(str(self.source_path)), self.identity, self._directory
                )
                retained_bindings = [
                    _SealedBind(intent, _mount_id_from_anchor(self._directory))
                ]
                for nested in target._view._bindings:
                    if (
                        nested.intent.view_root == target._path.canonical_path
                        or not nested.intent.view_root.is_relative_to(
                            target._path.canonical_path
                        )
                    ):
                        continue
                    if origin is None:
                        raise PermissionError("Host source origin is unavailable")
                    placement = origin / nested.intent.view_root.relative_to(
                        binding.intent.view_root
                    )
                    if nested.intent.backing.host_origin_path != placement:
                        raise PermissionError(
                            "Nested source has no matching Host route"
                        )
                    nested_route = walk_anchored(self._root, str(placement))
                    try:
                        if (
                            nested_route._held.identity
                            != nested.intent.backing._held.identity
                        ):
                            raise PermissionError(
                                "Nested source changed during retention"
                            )
                        with nested_route.borrow_descriptor() as descriptor:
                            nested_anchor = (
                                HeldDirectoryAnchor(descriptor, route=nested_route)
                                if isinstance(
                                    nested.intent.backing, HeldDirectoryAnchor
                                )
                                else HeldFileAnchor(descriptor, route=nested_route)
                            )
                    except BaseException:
                        nested_route.close()
                        raise
                    self._owned_anchors.append(nested_anchor)
                    retained_bindings.append(
                        _SealedBind(
                            FilesystemBindIntent(
                                placement, nested.intent.identity, nested_anchor
                            ),
                            _mount_id_from_anchor(nested_anchor),
                        )
                    )
                self._bindings = tuple(
                    sorted(
                        retained_bindings,
                        key=lambda item: len(item.intent.view_root.parts),
                        reverse=True,
                    )
                )
                self._sources = FilesystemSourceRegistry(
                    instance_id=self.identity.instance_id,
                    bindings=tuple(
                        FilesystemSourceBinding(
                            native_root=Path(str(item.intent.view_root)),
                            identity=item.intent.identity,
                        )
                        for item in self._bindings
                    ),
                )
            else:
                self._bindings = self._native_owner.bindings
                self._sources = self._native_owner.sources
            self._observation = _RetainedDirectoryObservation(self)
        except BaseException:
            for alias in self._alias_routes:
                alias.close()
            if directory is not None:
                directory.close()
            self._root.close()
            for anchor in self._owned_anchors:
                anchor.close()
            if self._native_owner is not None:
                self._native_owner.release()
            raise

    @property
    def host_path(self) -> Path:
        if self._host_path is None:
            raise NativeFilesystemViewUnavailable("The source is not a Host pathname")
        return self._host_path

    @property
    def host_location(self) -> Path | None:
        return self._host_path

    def require_current(self) -> None:
        if self._native_owner is not None:
            self._native_owner.require_current()
        self._root.require_current()
        self._directory.require_current()
        for alias in self._alias_routes:
            alias.require_current()

    def observe_route(self) -> RouteObservation:
        """Verify the retained directory once, as the admission boundary."""
        self.require_current()
        return RouteObservation(
            canonical_path=self.canonical_path,
            identity=self.identity,
            requested_identity=self.requested_identity,
            alias_identities=self.alias_identities,
            is_directory=True,
        )

    def _uses_native_home(
        self,
        path: str,
        *,
        is_write: bool,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None = None,
    ) -> bool:
        return False

    def requested_child_identity(self, path: PurePosixPath) -> FilesystemIdentity:
        if self.requested_identity == self.identity:
            return self._sources.object_at(Path(str(path))).identity
        return self.requested_identity.model_copy(
            update={
                "path": str(
                    PurePosixPath(self.requested_identity.path)
                    / path.relative_to(PurePosixPath(str(self.source_path)))
                )
            }
        )

    def _verify(self, target: HeldPath) -> None:
        for component in target._components:
            self._verify_component(component)

    def _verify_component(
        self, component: _Component, *, current_binding: _SealedBind | None = None
    ) -> None:
        """Check one route component against the source binding that owns it.

        `current_binding` names a binding whose backing the caller has just
        proven current, so its route is not walked again for this component.
        """
        if not component.path.is_relative_to(PurePosixPath(str(self.source_path))):
            if PurePosixPath(str(self.source_path)).is_relative_to(component.path):
                return
            raise PermissionError("Retained directory target left its source")
        binding = self._binding(component.path)
        if binding is not current_binding:
            binding.intent.backing.require_current()
        identity, link = _backing_entry(binding, component.path)
        if (
            identity != component.identity
            or link != component.link
            or (
                (
                    self._native_owner is not None
                    or binding.intent.identity.namespace is FilesystemNamespace.TASK
                )
                and component.mount_id != binding.mount_id
            )
        ):
            raise PermissionError("Retained directory target acquired another source")

    def held_child(
        self,
        parent: HeldFilesystemTarget,
        relative: str,
        name: str,
        *,
        storage_profile: SandboxProfile,
        proposal_veto: Callable[[FilesystemIdentity], None],
    ) -> HeldChildEntry:
        """One entry of a directory of this source, opened beneath its descriptor.

        `parent` is the directory at `relative`, acquired from this source by a
        full route walk without following a link, and the caller proves its
        route, this source and the storage boundary current before and after
        every use of it. The entry is opened beneath the parent's held
        descriptor without following a link, so it is that directory object's
        child and its canonical path is the parent's plus `name`, the path the
        full acquisition would also find. In the order the full acquisition
        uses: the requested identity goes to `proposal_veto` and the storage
        boundary is applied to the path before the entry is looked at; then
        only what the parent's route cannot prove is checked, which is the
        entry's own source binding, backing identity and mount. A link is
        reported, never followed or checked, so the caller takes its full
        acquisition instead. Every permission decision stays the caller's, for
        this one use; nothing here is remembered.
        """
        if name in ("", ".", "..") or "/" in name or "\x00" in name:
            raise ValueError("A held child is one basename")
        parent_path = PurePosixPath(relative)
        if parent_path.is_absolute() or ".." in parent_path.parts:
            raise ValueError("Source entry must stay relative")
        if parent._view is not self:
            raise PermissionError("Held child parent belongs to another source")
        path = PurePosixPath(str(self.source_path / relative)) / name
        if parent._path.canonical_path != path.parent or any(
            component.link is not None for component in parent._path._components
        ):
            return HeldChildEntry(None, None, None)
        requested = (
            self._sources.object_at(Path(str(path))).identity
            if self.requested_identity == self.identity
            else self.requested_identity.model_copy(
                update={
                    "path": str(
                        PurePosixPath(self.requested_identity.path) / parent_path / name
                    )
                }
            )
        )
        proposal_veto(self._sources.object_at(Path(str(path))).identity)
        aliases = (
            ()
            if self._requested_host_path is None
            else (str(self._requested_host_path / parent_path / name),)
        )
        self._require_source_storage(
            storage_profile, str(path), (str(path), *aliases), is_write=False
        )
        if self._storage_profile is not None:
            self._require_source_storage(
                self._storage_profile, str(path), (str(path),), is_write=False
            )
        with parent._path._held.borrow() as descriptor:
            observed = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISLNK(observed.st_mode):
                return HeldChildEntry(observed, None, None)
            opened = _open_component(descriptor, name)
            try:
                information = os.fstat(opened)
                component = _Component(
                    path,
                    _ObjectIdentity.from_stat(information),
                    None,
                    _mount_id(opened),
                )
            finally:
                os.close(opened)
        if component.identity != _ObjectIdentity.from_stat(observed):
            raise PermissionError("Filesystem component changed during capture")
        self._verify_component(
            component, current_binding=self._binding(parent._path.canonical_path)
        )
        identity = self._sources.object_at(
            Path(str(path)), extent=FilesystemObjectExtent.EXACT
        ).identity
        return HeldChildEntry(information, identity, requested)

    @contextmanager
    def borrow_descriptor(self) -> Iterator[int]:
        """Borrow the retained directory, a held resource verified at its use."""
        self.require_current()
        with self._directory._held.borrow() as descriptor:
            yield descriptor

    def prepare_creation(
        self,
        name: str,
        *,
        is_write: bool = True,
        storage_profile: SandboxProfile | None = None,
        proposal_veto: Callable[[FilesystemIdentity, FilesystemObjectExtent], None]
        | None = None,
    ) -> HeldProspectiveFilesystemTarget:
        if name in ("", ".", "..") or "/" in name or "\x00" in name:
            raise ValueError("Retained directory creation requires one basename")
        return super().prepare_creation(
            str(self.source_path / name),
            is_write=is_write,
            proposal_veto=proposal_veto,
            storage_profile=storage_profile,
        )

    def source_identity(self, relative: str) -> FilesystemIdentity:
        path = PurePosixPath(relative)
        if path.is_absolute() or ".." in path.parts or "\x00" in relative:
            raise ValueError("Source entry must stay relative")
        self.require_current()
        return self._sources.object_at(self.source_path / relative).identity

    def prepare_entry(
        self,
        relative: str,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
        follow_symlinks: bool = True,
    ) -> HeldFilesystemTarget:
        self.source_identity(relative)
        path = str(self.source_path / relative)
        self._require_storage_boundary(path, (path,), is_write=False)
        target = walk_anchored(
            self._root,
            path,
            follow_final_symlink=follow_final_symlink,
            follow_symlinks=follow_symlinks,
        )
        try:
            self._verify(target)
            self._require_storage_boundary(
                path,
                (
                    str(target.canonical_path),
                    *(str(alias) for alias in target.alias_paths),
                ),
                is_write=False,
            )
            if (
                extent is FilesystemObjectExtent.DIRECTORY
                and target._held.identity.kind != stat.S_IFDIR
            ):
                raise NotADirectoryError(path)
            identity = self._sources.object_at(
                Path(str(target.canonical_path)), extent=extent
            ).identity
            return HeldFilesystemTarget(self, target, identity, extent)
        except BaseException:
            target.close()
            raise

    def _require_source_storage(
        self,
        profile: SandboxProfile,
        requested: str,
        paths: tuple[str, ...],
        *,
        is_write: bool,
    ) -> None:
        if self._native_owner is None:
            require_published_storage(profile, requested, paths, is_write=is_write)
            return
        actual: list[str] = []
        for path in paths:
            selected = self._binding(_absolute(path))
            origin = selected.intent.backing.host_origin_path
            if origin is not None:
                actual.append(
                    str(origin / _absolute(path).relative_to(selected.intent.view_root))
                )
        require_published_storage(profile, requested, tuple(actual), is_write=is_write)

    def _require_storage_boundary(
        self,
        requested: str,
        paths: tuple[str, ...],
        *,
        is_write: bool,
        storage_profile: SandboxProfile | None = None,
    ) -> None:
        if storage_profile is not None:
            self._require_source_storage(
                storage_profile, requested, paths, is_write=is_write
            )
        if self._storage_profile is not None:
            self._require_source_storage(
                self._storage_profile, requested, paths, is_write=is_write
            )

    def require_published(
        self,
        relative: str,
        *,
        storage_profile: SandboxProfile,
        is_write: bool = False,
    ) -> None:
        """Apply the existing publication guard, using this effect's profile."""
        requested = PurePosixPath(relative)
        if requested.is_absolute() or ".." in requested.parts or "\x00" in relative:
            raise ValueError("Published directory entry must stay relative")
        self.require_current()
        path = str(self.source_path / relative)
        aliases = (
            ()
            if self._requested_host_path is None
            else (str(self._requested_host_path / requested),)
        )
        self._require_source_storage(
            storage_profile, path, (path, *aliases), is_write=is_write
        )
        try:
            target = walk_anchored(self._root, path, follow_final_symlink=False)
        except FileNotFoundError:
            missing = prepare_missing_anchored(self._root, path)
            try:
                self._verify(missing._parent)
                self._require_source_storage(
                    storage_profile,
                    path,
                    (
                        str(missing.canonical_path),
                        *(str(alias) for alias in missing.alias_paths),
                    ),
                    is_write=is_write,
                )
            finally:
                missing.close()
        else:
            try:
                self._verify(target)
                self._require_source_storage(
                    storage_profile,
                    path,
                    (
                        str(target.canonical_path),
                        *(str(alias) for alias in target.alias_paths),
                    ),
                    is_write=is_write,
                )
            finally:
                target.close()

    def close(self) -> None:
        for alias in self._alias_routes:
            alias.close()
        self._directory.close()
        self._root.close()
        for anchor in self._owned_anchors:
            anchor.close()
        if self._native_owner is not None:
            self._native_owner.release()
            self._native_owner = None


class HeldFilesystemParentEntry:
    """The same source-bound name across an authorized namespace transition."""

    def __init__(
        self,
        view: HeldFilesystemView | HostFilesystemResources,
        entry: HeldParentEntry,
        identity: FilesystemIdentity,
        aliases: tuple[FilesystemIdentity, ...],
        requested_identity: FilesystemIdentity,
    ) -> None:
        self._view = view
        self._entry = entry
        self.identity = identity
        self.alias_identities = aliases
        self.requested_identity = requested_identity
        self.canonical_path = entry.canonical_path
        self._binding = view._binding(PurePosixPath(self.canonical_path))

    def _require_source_current(self) -> None:
        self._view._observation.require_current()
        self._view._root.require_current()
        self._binding.intent.backing.require_current()
        if self._view._binding(PurePosixPath(self.canonical_path)) is not self._binding:
            raise PermissionError("Filesystem entry source binding changed")

    def require_current(self) -> None:
        """Verify the retained name once, as its admission boundary.

        A retained name is a held resource that outlives its admission (it is
        kept across an approval wait and a later Step), so each public use
        verifies the source and the entry itself: the path can be replaced
        outside this process at any time, and no earlier proof covers it.
        """
        self._require_source_current()
        with self._entry.borrow_parent():
            pass

    def observe_route(self) -> RouteObservation:
        self.require_current()
        return RouteObservation(
            canonical_path=self.canonical_path,
            identity=self.identity,
            requested_identity=self.requested_identity,
            alias_identities=self.alias_identities,
            is_directory=False,
        )

    @contextmanager
    def borrow_parent(self) -> Iterator[tuple[int, str]]:
        self._require_source_current()
        with self._entry.borrow_parent() as entry:
            yield entry

    def information(self) -> os.stat_result | None:
        with self.borrow_parent() as (parent, name):
            try:
                information = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                try:
                    _backing_entry(self._binding, PurePosixPath(self.canonical_path))
                except FileNotFoundError:
                    return None
                raise PermissionError(
                    "Missing filesystem entry disagrees with its source"
                ) from None
            descriptor = _open_component(parent, name)
            try:
                identity, link = _backing_entry(
                    self._binding, PurePosixPath(self.canonical_path)
                )
                observed_link = (
                    os.readlink(name, dir_fd=parent)
                    if stat.S_ISLNK(information.st_mode)
                    else None
                )
                if (
                    identity != _ObjectIdentity.from_stat(information)
                    or identity != _ObjectIdentity.from_stat(os.fstat(descriptor))
                    or link != observed_link
                    or (
                        (
                            isinstance(self._view, HeldFilesystemView)
                            or self.identity.namespace is FilesystemNamespace.TASK
                        )
                        and _mount_id(descriptor) != self._binding.mount_id
                    )
                ):
                    raise PermissionError("Filesystem entry left its pinned source")
            finally:
                os.close(descriptor)
            return information

    def close(self) -> None:
        self._entry.close()


class NativeFilesystemViewUnavailable(PermissionError):
    """The execution's native source observation has not been acquired."""


class RetainedSourceOwner(Protocol):
    """Constructor resources a retained directory reads after its process ends."""

    root: HeldDirectoryAnchor
    bindings: tuple[_SealedBind, ...]
    sources: FilesystemSourceRegistry

    def retain(self) -> RetainedSourceOwner: ...
    def release(self) -> None: ...
    def require_current(self) -> None: ...


def _retain_source_owner(
    view: HeldFilesystemView | HostFilesystemResources,
) -> RetainedSourceOwner:
    """A new reference to the source owner a retained directory reads through."""
    if isinstance(view, HeldFilesystemView):
        if view._source_owner is not None:
            return view._source_owner.retain()
        if view._code_run_sources is not None:
            return view._code_run_sources.retain()
    elif (
        isinstance(view, RetainedFilesystemDirectory) and view._native_owner is not None
    ):
        return view._native_owner.retain()
    raise NativeFilesystemViewUnavailable(
        "Constructor source has no independent resource owner"
    )


class CodeRunSourceLease:
    """A native view's constructor resources, owned apart from its process.

    Its launch owner seals it before ACK from the authenticated constructor
    export and the verified source forest, as a Run's source is sealed. It
    copies no permission result and outlives the Python process.
    """

    def __init__(
        self,
        view: HeldFilesystemView,
        *,
        context_id: ContextId,
        owner_loop: asyncio.AbstractEventLoop,
        namespace_owner: NativeNamespaceClaim | None,
    ) -> None:
        view.require_current()
        self.context_id = context_id
        self.sources = view._sources
        self._lock = RLock()
        self._references = 1
        self._loop = owner_loop
        self._disposal: asyncio.Task[None] | None = None
        self._anchors: list[HeldDirectoryAnchor | HeldFileAnchor] = []
        self._namespaces: list[_HeldDescriptor] = []
        self._namespace_claim: NativeNamespaceClaim | None = None
        self.root = HeldDirectoryAnchor(view._observation.root)
        self._anchors.append(self.root)
        try:
            if namespace_owner is not None:
                self._namespace_claim = namespace_owner.retain()
            for descriptor in (
                view._observation.user_namespace,
                view._observation.mount_namespace,
            ):
                if descriptor is not None:
                    self._namespaces.append(_HeldDescriptor(descriptor))
            descriptor = os.open(
                "/", getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC
            )
            try:
                host = HeldDirectoryAnchor(descriptor, host_root=True)
            finally:
                os.close(descriptor)
            self._anchors.append(host)
            bindings: list[_SealedBind] = []
            for binding in view._bindings:
                original = binding.intent.backing
                original.require_current()
                origin = original.host_origin_path
                route = None if origin is None else walk_anchored(host, str(origin))
                try:
                    with original._held.borrow() as descriptor:
                        if (
                            route is not None
                            and route._held.identity != original._held.identity
                        ):
                            raise PermissionError(
                                "Source origin changed during retention"
                            )
                        backing = (
                            HeldDirectoryAnchor(descriptor, route=route)
                            if isinstance(original, HeldDirectoryAnchor)
                            else HeldFileAnchor(descriptor, route=route)
                        )
                except BaseException:
                    if route is not None:
                        route.close()
                    raise
                self._anchors.append(backing)
                bindings.append(
                    _SealedBind(
                        FilesystemBindIntent(
                            binding.intent.view_root, binding.intent.identity, backing
                        ),
                        binding.mount_id,
                    )
                )
            self.bindings = tuple(bindings)
            self.require_current()
        except BaseException:
            self._references = 0
            self._destroy_descriptors()
            if self._namespace_claim is not None:
                self._namespace_claim.close()
            raise

    @property
    def references(self) -> int:
        with self._lock:
            return self._references

    def retain(self) -> Self:
        with self._lock:
            self.require_current()
            self._references += 1
            return self

    def require_current(self) -> None:
        with self._lock:
            if self._references <= 0:
                raise NativeFilesystemViewUnavailable("The source resource has ended")
            self.root.require_current()
            for namespace in self._namespaces:
                with namespace.borrow():
                    pass

    def release(self) -> None:
        with self._lock:
            if self._references <= 0:
                return
            self._references -= 1
            if self._references:
                return
            self._loop.call_soon_threadsafe(self._start_disposal)

    def _start_disposal(self) -> None:
        with self._lock:
            if self._disposal is None:
                self._disposal = self._loop.create_task(
                    self._dispose(), name=f"code-run-source-close:{self.context_id}"
                )
                self._disposal.add_done_callback(self._observe_disposal)

    @staticmethod
    def _observe_disposal(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    def _destroy_descriptors(self) -> None:
        with ExitStack() as release:
            for namespace in self._namespaces:
                release.callback(namespace.close)
            for anchor in self._anchors:
                release.callback(anchor.close)

    async def _dispose(self) -> None:
        # The last namespace/root close can unmount a large tree off the loop.
        worker = self._loop.run_in_executor(None, self._destroy_descriptors)
        try:
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                await asyncio.shield(worker)
                raise
        finally:
            if self._namespace_claim is not None:
                self._namespace_claim.close()
                await self._namespace_claim.release()

    async def settle_if_closed(self) -> bool:
        with self._lock:
            if self._references:
                return False
            self._start_disposal()
            disposal = self._disposal
        if disposal is None:
            raise RuntimeError("Native source destruction has no owner")
        await asyncio.shield(disposal)
        return True


class CodeRunSources:
    """One native view's constructor source, held for each live CodeRun.

    The process holds the source from ACK until it ends, and each CodeRun
    from its start to its end. A directory retained during a live CodeRun
    takes a reference of its own, so a file watch or a later Shell keeps
    the source after the CodeRun and its process have ended.
    """

    def __init__(self, lease: CodeRunSourceLease) -> None:
        self._lease = lease
        self._lock = RLock()
        self._live: set[CodeRunId] = set()
        self._ended = False

    @property
    def live(self) -> frozenset[CodeRunId]:
        with self._lock:
            return frozenset(self._live)

    def open(self, code_run_id: CodeRunId) -> None:
        with self._lock:
            if self._ended:
                raise NativeFilesystemViewUnavailable("The process source has ended")
            if code_run_id in self._live:
                raise PermissionError("The CodeRun already holds its source")
            self._lease.retain()
            self._live.add(code_run_id)

    def close(self, code_run_id: CodeRunId) -> None:
        with self._lock:
            if code_run_id not in self._live:
                return
            self._live.remove(code_run_id)
            self._lease.release()

    @contextmanager
    def held_for(self, code_run_id: CodeRunId) -> Iterator[None]:
        """Hold the source from the CodeRun's start to its end."""
        self.open(code_run_id)
        try:
            yield
        finally:
            self.close(code_run_id)

    def retain(self) -> CodeRunSourceLease:
        with self._lock:
            if not self._live:
                raise NativeFilesystemViewUnavailable(
                    "No live CodeRun holds the constructor source"
                )
            return self._lease.retain()

    def end(self) -> None:
        """Release the process's own hold; CodeRuns and retained directories keep theirs."""
        with self._lock:
            if self._ended:
                return
            self._ended = True
            self._lease.release()

    async def settle(self) -> bool:
        """Join the source's destruction once nothing holds it."""
        return await self._lease.settle_if_closed()


def retain_host_directory(
    path: Path,
    identity: FilesystemIdentity,
    aliases: tuple[FilesystemIdentity, ...],
    *,
    requested_identity: FilesystemIdentity,
    storage_profile: SandboxProfile,
) -> RetainedFilesystemDirectory:
    """Prepare a Host-managed resource from its owner's construction origin.

    The owning service supplies and validates that origin against its actual
    Context directory/resource records. This function proves the selected
    physical route and retains it; it does not attest a Task namespace or
    grant access from caller-supplied identity fields.
    """
    descriptor = os.open(
        "/", getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC
    )
    try:
        root = HeldDirectoryAnchor(descriptor, host_root=True)
    finally:
        os.close(descriptor)
    try:
        route = walk_anchored(root, str(path))
        try:
            with route.borrow_descriptor() as descriptor:
                source = HeldDirectoryAnchor(descriptor, route=route)
        except BaseException:
            route.close()
            raise
        try:
            resources = HostFilesystemResources(
                None,
                instance_id=identity.instance_id,
                storage_profile=storage_profile,
                origin_intents=(
                    FilesystemBindIntent(route.canonical_path, identity, source),
                ),
            )
            try:
                target = resources.prepare_host_target(
                    str(path), FilesystemObjectExtent.DIRECTORY
                )
                try:
                    if target.identity != identity:
                        raise PermissionError(
                            "Host-managed directory differs from its declaring source"
                        )
                    retained = target._retain(target.observe_route())
                    retained.requested_identity = requested_identity
                    retained.alias_identities = tuple(
                        dict.fromkeys((*retained.alias_identities, *aliases))
                    )
                    return retained
                finally:
                    target.close()
            finally:
                resources.close()
        finally:
            source.close()
    finally:
        root.close()


class NativeExecutionContextBuilder(Protocol):
    async def build_context(
        self,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> StepKernelCtx: ...


@dataclass(frozen=True)
class _NativeExecution:
    view: HeldFilesystemView
    context_builder: NativeExecutionContextBuilder | None


class NativeFilesystemViews:
    """Host-owned live observations, scoped to one exact admitted execution."""

    def __init__(self) -> None:
        self._views: dict[tuple[InstanceId, ContextId, RunId], _NativeExecution] = {}
        self._lock = RLock()
        self._source_owners: dict[
            tuple[InstanceId, ContextId, RunId], list[NativeFilesystemSourceLease]
        ] = {}

    def publish(
        self,
        instance_id: InstanceId,
        context_id: ContextId,
        run_id: RunId,
        view: HeldFilesystemView,
        execution_context_builder: NativeExecutionContextBuilder | None = None,
    ) -> None:
        view.require_current()
        if view._sources.instance_id != instance_id:
            raise PermissionError("Native view belongs to another Instance")
        if view._source_owner is not None and (
            view._source_owner.context_id != context_id
            or view._source_owner.run_id != run_id
        ):
            raise PermissionError("Native source owner belongs to another execution")
        key = (instance_id, context_id, run_id)
        with self._lock:
            if key in self._views:
                raise PermissionError("Execution already owns a native filesystem view")
            self._views[key] = _NativeExecution(view, execution_context_builder)
            if view._source_owner is not None:
                self._source_owners.setdefault(key, []).append(view._source_owner)

    async def settle_sources(self, context_id: ContextId) -> None:
        """Join ended resources; still-retained sources belong to their callers."""
        with self._lock:
            sources = tuple(
                (key, owner)
                for key, owners in self._source_owners.items()
                if key[1] == context_id
                for owner in owners
            )
        for key, owner in sources:
            if await owner.settle_if_closed():
                with self._lock:
                    retained = self._source_owners.get(key)
                    if retained is not None and owner in retained:
                        retained.remove(owner)
                        if not retained:
                            del self._source_owners[key]

    def lookup(
        self, instance_id: InstanceId, context_id: ContextId, run_id: RunId | None
    ) -> HeldFilesystemView:
        with self._lock:
            execution = (
                None
                if run_id is None
                else self._views.get((instance_id, context_id, run_id))
            )
            if execution is None:
                raise NativeFilesystemViewUnavailable(
                    "Execution has no acquired native filesystem view"
                )
            try:
                execution.view.require_current()
            except PermissionError as error:
                raise NativeFilesystemViewUnavailable(
                    "Execution native filesystem observation is no longer current"
                ) from error
            return execution.view

    def lookup_execution(
        self, instance_id: InstanceId, context_id: ContextId, run_id: RunId
    ) -> NativeExecutionContextBuilder:
        with self._lock:
            self.lookup(instance_id, context_id, run_id)
            execution = self._views[(instance_id, context_id, run_id)]
            if execution.context_builder is None:
                raise NativeFilesystemViewUnavailable(
                    "Native observation has no bound execution context"
                )
            return execution.context_builder

    def withdraw(
        self,
        instance_id: InstanceId,
        context_id: ContextId,
        run_id: RunId,
        view: HeldFilesystemView,
    ) -> None:
        key = (instance_id, context_id, run_id)
        with self._lock:
            execution = self._views.get(key)
            if execution is not None and execution.view is view:
                del self._views[key]
