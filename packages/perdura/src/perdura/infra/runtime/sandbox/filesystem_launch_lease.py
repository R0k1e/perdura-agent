"""Own the held source anchors and denial masks of a native filesystem plan."""

import os
import stat
import sys
from pathlib import Path, PurePosixPath
from threading import Lock

from perdura.abi.execution.context import FilesystemDirectoryPort
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.filesystem_plan import (
    FilesystemBindingPlan,
    FilesystemSourcePlacement,
    FilesystemSourceProjection,
)
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.infra.runtime.sandbox.filesystem_bind_plan import (
    NativeFilesystemBinding,
    NativeFilesystemDenialMask,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    FilesystemBindIntent,
    HeldDirectoryAnchor,
    HeldFileAnchor,
    HeldPath,
    NativeFilesystemViewUnavailable,
    walk_anchored,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeLease


def _direct_entry_has_no_alias(anchor: HeldDirectoryAnchor, name: str) -> bool:
    """Observe a direct name through its held parent without following aliases.

    Missing names are not opened and receive no inode or native source claim.
    """
    anchor.require_current()
    with anchor._held.borrow() as descriptor:
        readable = os.open(
            ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=descriptor
        )
        try:
            with os.scandir(readable) as entries:
                entry = next((entry for entry in entries if entry.name == name), None)
                return entry is None or not entry.is_symlink()
        finally:
            os.close(readable)


class _SharedAnchor:
    def __init__(self, anchor: HeldDirectoryAnchor | HeldFileAnchor) -> None:
        self.anchor = anchor
        self.holders = 1


class _HostSourceAnchors:
    """Anchors of Host-owned sources, held once per process and route.

    Every resident CodeRun process pins the same package roots, package locks
    and sealed runtime roots, so one pair of descriptors per source serves
    every lease that pins the same object, and the last holder closes it. A
    lease that finds the route resolving to another object gets an anchor of
    its own object, as an unshared acquisition would.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._root: HeldDirectoryAnchor | None = None
        self._current: dict[str, _SharedAnchor] = {}
        self._held: dict[int, _SharedAnchor] = {}

    def acquire(self, path: str) -> HeldDirectoryAnchor | HeldFileAnchor:
        with self._lock:
            root = self._root
            if root is None:
                descriptor = os.open(
                    "/",
                    getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC,
                )
                try:
                    root = HeldDirectoryAnchor(descriptor, host_root=True)
                finally:
                    os.close(descriptor)
                self._root = root
            try:
                route = walk_anchored(root, path)
                try:
                    shared = self._current.get(path)
                    if shared is not None and _same_route(shared.anchor, route):
                        try:
                            shared.anchor.require_current()
                        except PermissionError:
                            shared = None
                        else:
                            shared.holders += 1
                            route.close()
                            return shared.anchor
                    with route._held.borrow() as descriptor:
                        anchor = (
                            HeldDirectoryAnchor(descriptor, route=route)
                            if stat.S_ISDIR(os.fstat(descriptor).st_mode)
                            else HeldFileAnchor(descriptor, route=route)
                        )
                except BaseException:
                    route.close()
                    raise
                shared = _SharedAnchor(anchor)
                self._current[path] = shared
                self._held[id(anchor)] = shared
                return anchor
            finally:
                self._close_root_if_unused()

    def release(self, anchor: HeldDirectoryAnchor | HeldFileAnchor) -> None:
        with self._lock:
            shared = self._held[id(anchor)]
            shared.holders -= 1
            if shared.holders:
                return
            del self._held[id(anchor)]
            self._current = {
                path: item for path, item in self._current.items() if item is not shared
            }
            try:
                anchor.close()
            finally:
                self._close_root_if_unused()

    def _close_root_if_unused(self) -> None:
        if self._root is not None and not self._held:
            self._root.close()
            self._root = None


def _same_route(anchor: HeldDirectoryAnchor | HeldFileAnchor, route: HeldPath) -> bool:
    held = anchor._route
    return (
        held is not None
        and held.canonical_path == route.canonical_path
        and held._components == route._components
        and held._held.identity == route._held.identity
    )


# Process scope: a source anchor is the same object for every lease of this
# process, like a cache entry's lease lock.
_HOST_SOURCE_ANCHORS = _HostSourceAnchors()


def _shared_source(binding: FilesystemSourcePlacement) -> bool:
    """Whether a source is the Host's own, the same for every Context."""

    return (
        binding.identity.namespace is FilesystemNamespace.HOST
        and binding.identity.owner_context_id is None
        and binding.native_root != Path("/")
    )


class NativeFilesystemLaunchLease:
    """Pin the origin of each bound source for as long as its owner holds it.

    The lease holds descriptor anchors for the host root, every bound source and
    the launch directory, and the denial masks. Its owner decides how long that
    is: a sandbox process keeps one for the sandbox's whole life, and the held
    filesystem view and host resources read the same anchors throughout for
    mount ids, origin identity checks and host origin path resolution, so a
    source replaced after binding is detected rather than followed. A
    short-lived launch owner closes its lease when that launch ends. `close`
    releases every descriptor. The Host's own sources share one anchor per
    process with every other lease that pins the same object.
    """

    def __init__(self) -> None:
        self._anchors: list[HeldDirectoryAnchor | HeldFileAnchor] = []
        self._shared: list[HeldDirectoryAnchor | HeldFileAnchor] = []
        self._mask_descriptors: list[int] = []
        self.cwd_descriptor: int | None = None
        # A second descriptor of the same held cwd for bwrap's --bind-fd. The
        # workload entry closes cwd_descriptor after fchdir, before bwrap runs.
        self.cwd_bind_descriptor: int | None = None
        self.intents: tuple[FilesystemBindIntent, ...] = ()
        self.file_bindings: tuple[NativeFilesystemBinding, ...] = ()
        self.file_denial_masks: tuple[NativeFilesystemDenialMask, ...] = ()

    @classmethod
    def acquire(
        cls,
        *,
        sources: FilesystemSourceProjection,
        bindings: tuple[FilesystemBindingPlan, ...],
        profile: SandboxProfile,
        process_home_lease: ProcessHomeLease | None,
        constructor_private_tmp: bool,
        launch_directory: FilesystemDirectoryPort | None = None,
    ) -> "NativeFilesystemLaunchLease":
        lease = cls()
        try:
            lease._acquire(
                sources=sources,
                bindings=bindings,
                profile=profile,
                process_home_lease=process_home_lease,
                constructor_private_tmp=constructor_private_tmp,
            )
            if launch_directory is not None:
                lease._pin_cwd(launch_directory, sources=sources, profile=profile)
        except BaseException:
            lease.close()
            raise
        return lease

    def _acquire(
        self,
        *,
        sources: FilesystemSourceProjection,
        bindings: tuple[FilesystemBindingPlan, ...],
        profile: SandboxProfile,
        process_home_lease: ProcessHomeLease | None,
        constructor_private_tmp: bool,
    ) -> None:
        home = None if profile is None else profile.process_home
        intents: list[FilesystemBindIntent] = []
        root_descriptor = os.open(
            "/", getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC
        )
        try:
            host_root = HeldDirectoryAnchor(root_descriptor, host_root=True)
        finally:
            os.close(root_descriptor)
        self._anchors.append(host_root)
        for binding in sources.bindings:
            if (
                constructor_private_tmp
                and str(binding.native_root) == SANDBOX_TEMPORARY_DIRECTORY
            ):
                continue
            previous = next(
                (
                    intent
                    for intent in intents
                    if str(intent.view_root) == str(binding.native_root)
                ),
                None,
            )
            if previous is not None:
                if previous.identity != binding.identity:
                    raise PermissionError("Filesystem source placement is ambiguous")
                continue
            if (
                home is not None
                and str(binding.native_root) == home.host_home
                and process_home_lease is not None
            ):
                backing = process_home_lease.merged_anchor
            elif _shared_source(binding):
                backing = _HOST_SOURCE_ANCHORS.acquire(str(binding.native_root))
                self._shared.append(backing)
            else:
                route = walk_anchored(host_root, str(binding.native_root))
                try:
                    with route._held.borrow() as descriptor:
                        backing = (
                            HeldDirectoryAnchor(descriptor, route=route)
                            if stat.S_ISDIR(os.fstat(descriptor).st_mode)
                            else HeldFileAnchor(descriptor, route=route)
                        )
                except BaseException:
                    route.close()
                    raise
                self._anchors.append(backing)
            intents.append(
                FilesystemBindIntent(
                    PurePosixPath(str(binding.native_root)), binding.identity, backing
                )
            )
        native_bindings: list[NativeFilesystemBinding] = []
        acquired_directories: list[
            tuple[NativeFilesystemBinding, HeldDirectoryAnchor]
        ] = []
        for planned in sorted(
            bindings, key=lambda item: len(PurePosixPath(item.destination.path).parts)
        ):
            destination = PurePosixPath(planned.destination.path)
            if sources.object_at(Path(str(destination))).identity != planned.identity:
                raise PermissionError("Native bind does not match its source origin")
            candidates = tuple(
                intent
                for intent in intents
                if destination.is_relative_to(intent.view_root)
                and intent.identity.model_copy(
                    update={
                        "path": str(
                            PurePosixPath(intent.identity.path)
                            / destination.relative_to(intent.view_root)
                        )
                    }
                )
                == planned.identity
            )
            if not candidates:
                if (
                    constructor_private_tmp
                    and planned.identity.namespace is FilesystemNamespace.TASK
                    and any(
                        item.native_root == Path(SANDBOX_TEMPORARY_DIRECTORY)
                        and item.identity.namespace is FilesystemNamespace.TASK
                        and item.identity.owner_context_id
                        == planned.identity.owner_context_id
                        and PurePosixPath(planned.identity.path).is_relative_to(
                            item.identity.path
                        )
                        for item in sources.bindings
                    )
                    and destination.is_relative_to(SANDBOX_TEMPORARY_DIRECTORY)
                ):
                    continue
                raise PermissionError("Native binding has no held source root")
            source = max(candidates, key=lambda intent: len(intent.view_root.parts))
            relative = destination.relative_to(source.view_root)
            # Only direct entries of the very same acquired source anchor are
            # redundant. A nested source, another mount witness or an alias
            # must retain its own existing-source acquisition below.
            if (
                isinstance(source.backing, HeldDirectoryAnchor)
                and len(relative.parts) == 1
                and any(
                    parent.destination.path == str(source.view_root)
                    and parent.level is planned.level
                    and anchor is source.backing
                    and parent.identity.model_copy(
                        update={
                            "path": str(PurePosixPath(parent.identity.path) / relative)
                        }
                    )
                    == planned.identity
                    for parent, anchor in acquired_directories
                )
                and not any(
                    destination == PurePosixPath(hole.path)
                    or (
                        hole.extent is FilesystemObjectExtent.DIRECTORY
                        and destination.is_relative_to(hole.path)
                    )
                    or (
                        planned.destination.extent is FilesystemObjectExtent.DIRECTORY
                        and PurePosixPath(hole.path).is_relative_to(destination)
                    )
                    for hole in profile.file_refusals
                )
                and _direct_entry_has_no_alias(source.backing, relative.name)
            ):
                continue
            if not relative.parts:
                backing = source.backing
            elif isinstance(source.backing, HeldFileAnchor):
                if relative.parts:
                    raise PermissionError("An exact file source has no descendants")
                backing = source.backing
            else:
                target = walk_anchored(source.backing, "/" + str(relative))
                try:
                    with target._held.borrow() as descriptor:
                        backing = (
                            HeldDirectoryAnchor(descriptor, route=target)
                            if stat.S_ISDIR(os.fstat(descriptor).st_mode)
                            else HeldFileAnchor(descriptor, route=target)
                        )
                except BaseException:
                    target.close()
                    raise
                self._anchors.append(backing)
            with backing._held.borrow() as descriptor:
                native_bindings.append(
                    NativeFilesystemBinding(
                        destination=planned.destination,
                        source_fd=descriptor,
                        identity=planned.identity,
                        level=planned.level,
                    )
                )
            if (
                isinstance(backing, HeldDirectoryAnchor)
                and planned.destination.extent is FilesystemObjectExtent.DIRECTORY
            ):
                acquired_directories.append((native_bindings[-1], backing))
            if not any(intent.view_root == destination for intent in intents):
                intents.append(
                    FilesystemBindIntent(destination, planned.identity, backing)
                )
        self.intents = tuple(intents)
        self.file_bindings = tuple(native_bindings)
        if sys.platform == "linux" and constructor_private_tmp and profile is not None:
            masks: list[NativeFilesystemDenialMask] = []
            for boundary in profile.file_refusals:
                if boundary.extent is not FilesystemObjectExtent.EXACT:
                    continue
                try:
                    entry = walk_anchored(
                        host_root, boundary.path, follow_final_symlink=False
                    )
                except FileNotFoundError:
                    continue
                try:
                    with entry.borrow_descriptor() as descriptor:
                        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                            continue
                    mask = os.memfd_create("perdura-filesystem-denial", os.MFD_CLOEXEC)
                    self._mask_descriptors.append(mask)
                    os.fchmod(mask, 0)
                    masks.append(
                        NativeFilesystemDenialMask(destination=boundary, source_fd=mask)
                    )
                finally:
                    entry.close()
            self.file_denial_masks = tuple(masks)

    def _pin_cwd(
        self,
        directory: FilesystemDirectoryPort,
        *,
        sources: FilesystemSourceProjection,
        profile: SandboxProfile,
    ) -> None:
        """Pin comparison evidence for a cwd already present in the native view.

        The descriptor is never a post-pivot working directory. bwrap binds its
        duplicate over the cwd path inside the completed view, so the command
        starts in this held object by construction.
        """
        directory.require_current()
        path = directory.canonical_path
        if not any(
            item.destination.extent is FilesystemObjectExtent.DIRECTORY
            and item.destination.contains(path)
            for item in self.file_bindings
        ) or any(item.refuses(path) for item in profile.file_refusals):
            raise NativeFilesystemViewUnavailable(
                "Shell cwd has no permitted native directory projection"
            )
        if sources.object_at(Path(path)).identity != directory.identity:
            raise PermissionError("Shell cwd source identity changed")
        candidates = [
            item for item in self.intents if Path(path).is_relative_to(item.view_root)
        ]
        if not candidates:
            raise NativeFilesystemViewUnavailable("Shell cwd has no held native source")
        source = max(candidates, key=lambda item: len(item.view_root.parts))
        if not isinstance(source.backing, HeldDirectoryAnchor):
            raise NativeFilesystemViewUnavailable("Shell cwd source is not a directory")
        relative = Path(path).relative_to(source.view_root)
        route = walk_anchored(source.backing, "/" + str(relative))
        try:
            with (
                route.borrow_descriptor() as descriptor,
                directory.borrow_descriptor() as prepared,
            ):
                actual = os.fstat(descriptor)
                expected = os.fstat(prepared)
                if not stat.S_ISDIR(actual.st_mode) or (
                    actual.st_dev,
                    actual.st_ino,
                ) != (expected.st_dev, expected.st_ino):
                    raise PermissionError("Prepared Shell cwd backing has changed")
                anchor = HeldDirectoryAnchor(descriptor, route=route)
            self._anchors.append(anchor)
            with anchor._held.borrow() as descriptor:
                self.cwd_descriptor = descriptor
                self.cwd_bind_descriptor = os.dup(descriptor)
        except BaseException:
            route.close()
            raise
        directory.require_current()

    @property
    def pass_fds(self) -> tuple[int, ...]:
        return tuple(
            dict.fromkeys(
                (
                    *(binding.source_fd for binding in self.file_bindings),
                    *(
                        (self.cwd_descriptor,)
                        if self.cwd_descriptor is not None
                        else ()
                    ),
                    *(
                        (self.cwd_bind_descriptor,)
                        if self.cwd_bind_descriptor is not None
                        else ()
                    ),
                    *(mask.source_fd for mask in self.file_denial_masks),
                )
            )
        )

    def close(self) -> None:
        for anchor in reversed(self._anchors):
            anchor.close()
        self._anchors.clear()
        for anchor in reversed(self._shared):
            _HOST_SOURCE_ANCHORS.release(anchor)
        self._shared.clear()
        for descriptor in self._mask_descriptors:
            os.close(descriptor)
        self._mask_descriptors.clear()
        if self.cwd_bind_descriptor is not None:
            os.close(self.cwd_bind_descriptor)
        self.cwd_bind_descriptor = None
        self.cwd_descriptor = None
        self.intents = ()
        self.file_bindings = ()
        self.file_denial_masks = ()

    async def aclose(self) -> None:
        self.close()

    def require_current(self) -> None:
        for anchor in (*self._anchors, *self._shared):
            anchor.require_current()
        for descriptor in self._mask_descriptors:
            os.fstat(descriptor)
        if self.cwd_bind_descriptor is not None:
            os.fstat(self.cwd_bind_descriptor)
