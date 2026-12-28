"""Host-managed memory I/O through held targets and one current authorization port."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex

from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFileStatus,
    MemoryFilesystemAuthorization,
    MemoryFilesystemPort,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    provider_stop_marked,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HeldDirectoryAnchor,
    HeldMissingPath,
    HeldPath,
    prepare_missing_anchored,
    walk_anchored,
)
from perdura.kernel.context.filesystem_sources import FilesystemSourceRegistry
from perdura.primitive.identities import ContextId


def _sync_directory(held: int) -> None:
    """Synchronize the directory a held descriptor names.

    A held Linux descriptor is O_PATH, which fsync always refuses with EBADF;
    the readable descriptor is opened relative to it, so no path is resolved
    again between the held identity and the synchronization.
    """

    readable = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=held)
    try:
        os.fsync(readable)
    finally:
        os.close(readable)


def _entries(held: int) -> dict[str, os.stat_result]:
    """What a held directory contains, in the order of the names."""

    readable = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=held)
    try:
        with os.scandir(readable) as entries:
            return {
                entry.name: entry.stat(follow_symlinks=False)
                for entry in sorted(entries, key=lambda entry: entry.name)
            }
    finally:
        os.close(readable)


def _identity(observed: os.stat_result) -> tuple[int, int, int]:
    return observed.st_dev, observed.st_ino, stat.S_IFMT(observed.st_mode)


def _held_status(target: HeldPath) -> os.stat_result:
    with target.borrow_descriptor() as descriptor:
        return os.fstat(descriptor)


def _named(
    directory: FilesystemPermissionObject, name: str
) -> FilesystemPermissionObject:
    return directory.model_copy(update={"path": str(Path(directory.path) / name)})


class UnadoptableMemoryDirectory(PermissionError):
    """Something other than a plain directory appeared at the store's root.

    The Host adopts a directory an Agent created at the store's root with
    ordinary file writes. A symlink, a file, or a directory reached through a
    link is not adopted: the store is unavailable until the path is removed,
    and the refusal reaches the Agent as an ordinary error, never a Run
    failure.
    """

    def __init__(self, root: Path) -> None:
        super().__init__(
            f"The memory store at {root} is not a plain directory, so it is "
            "unavailable; remove that path and create documents with wiki.write"
        )


class HostMemoryResource:
    """A real Host directory placement; it makes no Task namespace claim."""

    def __init__(
        self,
        *,
        root: Path,
        owner: ContextId,
        sources: FilesystemSourceRegistry,
        instance_root: Path,
        ownership_object: FilesystemPermissionObject,
    ) -> None:
        self.root = root
        self.owner = owner
        self.sources = sources
        self.instance_root = instance_root.resolve()
        self.ownership_object = ownership_object
        descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            self._host = HeldDirectoryAnchor(descriptor)
        finally:
            os.close(descriptor)
        self._closed = False
        self._root: HeldPath | None = None
        self._ancestor: HeldPath | None = None
        self._ancestor_path: Path | None = None
        candidate = root
        try:
            while True:
                try:
                    observed = walk_anchored(self._host, str(candidate))
                except FileNotFoundError:
                    candidate = candidate.parent
                    continue
                if candidate == root:
                    self._root = observed
                else:
                    self._ancestor = observed
                    self._ancestor_path = candidate
                break
        except BaseException:
            self._host.close()
            raise

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._root is not None:
                self._root.close()
            if self._ancestor is not None:
                self._ancestor.close()
            self._host.close()

    def require_current(self) -> None:
        if self._closed:
            if provider_stop_marked():
                raise ProviderRequestStopped("Host stop closed the memory resource")
            raise PermissionError("Memory filesystem resource has ended")
        self._host.require_current()
        if self._root is not None:
            self._root.require_current()
        elif self._ancestor is not None:
            self._ancestor.require_current()
            try:
                appeared = walk_anchored(
                    self._host, str(self.root), follow_final_symlink=False
                )
            except FileNotFoundError:
                return
            self._adopt(appeared)

    def _adopt(self, appeared: HeldPath) -> None:
        """Hold a store root an Agent created with ordinary file writes.

        The root is adopted only when it is a plain directory reached from the
        held ancestor by the names alone, so the store reads what the Agent
        wrote and its index is rebuilt from those files on the next read.
        """

        ancestor = self._ancestor
        if ancestor is None or self._ancestor_path is None:
            appeared.close()
            raise UnadoptableMemoryDirectory(self.root)
        expected = Path(str(ancestor.canonical_path)) / self.root.relative_to(
            self._ancestor_path
        )
        with appeared.borrow_descriptor() as descriptor:
            directory = stat.S_ISDIR(os.fstat(descriptor).st_mode)
        if not directory or Path(str(appeared.canonical_path)) != expected:
            appeared.close()
            raise UnadoptableMemoryDirectory(self.root)
        self._root = appeared
        self._ancestor = None
        self._ancestor_path = None
        ancestor.close()

    def _inside(self, path: Path) -> None:
        if (
            not path.is_absolute()
            or ".." in path.parts
            or not (path.is_relative_to(self.root) or self.root.is_relative_to(path))
        ):
            raise ValueError("Memory I/O requires a path inside its explicit store")

    def _object(
        self, path: Path, extent: FilesystemObjectExtent
    ) -> FilesystemPermissionObject:
        if path.is_relative_to(self.instance_root) and not any(
            path.is_relative_to(binding.native_root)
            for binding in self.sources.bindings
            if binding.native_root != Path("/")
        ):
            raise PermissionError("Memory cannot access protected Instance storage")
        return self.sources.object_at(path, extent=extent)

    def _aliases(
        self, target: HeldPath | HeldMissingPath
    ) -> tuple[FilesystemPermissionObject, ...]:
        return tuple(
            self._object(Path(str(alias)), FilesystemObjectExtent.EXACT)
            for alias in target.alias_paths
        )

    def _requirement(
        self,
        path: Path,
        access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> PermissionRequirement:
        return PermissionRequirement(
            object=self._object(path, extent),
            level=PermissionLevel.READ_WRITE
            if access is FileAccess.READ_WRITE
            else PermissionLevel.READ,
        )

    def _canonical_missing(self, path: Path) -> Path:
        candidate = path
        suffix: list[str] = []
        while True:
            try:
                observed = walk_anchored(self._host, str(candidate))
            except FileNotFoundError:
                suffix.append(candidate.name)
                candidate = candidate.parent
                continue
            try:
                return Path(str(observed.canonical_path)).joinpath(*reversed(suffix))
            finally:
                observed.close()

    def prepare_access(self, access: FileAccess, goal_epoch: int) -> MemoryAccessTarget:
        self.require_current()
        requested = self.ownership_object
        canonical = (
            Path(str(self._root.canonical_path))
            if self._root is not None
            else self._canonical_missing(self.root)
        )
        requirement = self._requirement(
            canonical, access, FilesystemObjectExtent.DIRECTORY
        )
        ownership = PermissionRequirement(object=requested, level=requirement.level)
        aliases = () if requested == requirement.object else (requested,)
        missing: list[PermissionRequirement] = []
        if access is FileAccess.READ_WRITE:
            parent = self.root.parent
            while True:
                try:
                    observed = walk_anchored(self._host, str(parent))
                except FileNotFoundError:
                    missing.append(
                        self._requirement(self._canonical_missing(parent), access)
                    )
                    parent = parent.parent
                    continue
                observed.close()
                break
        return MemoryAccessTarget(
            context_id=self.owner,
            goal_epoch=goal_epoch,
            requirement=requirement,
            ownership=(ownership,),
            refusal_aliases=aliases,
            additional_requirements=tuple(reversed(missing)),
        )

    def filesystem(
        self, authority: MemoryFilesystemAuthorization
    ) -> MemoryFilesystemPort:
        self.require_current()
        return _HostMemoryFilesystem(self, authority)


class _HostMemoryFilesystem:
    """An operation owns its metadata-selected routes until the capability closes.

    A directory is held and decided once, and its plain entries are observed
    together, so an unchanged document costs no walk and no decision of its
    own. A document is decided alone where a protected path lies in its
    directory, and compared with what was observed before its text is used.
    Links and written files keep a full route in `_targets`. Whoever ends the
    operation checks the store's root before it uses the result.
    """

    def __init__(
        self, resource: HostMemoryResource, authority: MemoryFilesystemAuthorization
    ) -> None:
        self.resource = resource
        self.authority = authority
        self._targets: dict[tuple[Path, bool], HeldPath] = {}
        self._held: dict[Path, HeldDirectoryAnchor] = {}
        self._entries: dict[Path, os.stat_result] = {}
        self._directories: dict[Path, tuple[str, ...]] = {}
        self._planned: dict[Path, PermissionRequirement] = {}
        self._closed = False
        try:
            self._prepare_reads()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            for target in self._targets.values():
                target.close()
            self._targets.clear()
            for directory in self._held.values():
                directory.close()
            self._held.clear()
            self._entries.clear()

    def _capture(self, path: Path, *, follow: bool = True) -> HeldPath:
        self.resource._inside(path)
        self.resource.require_current()
        target = walk_anchored(
            self.resource._host, str(path), follow_final_symlink=follow
        )
        try:
            requirement = self.resource._requirement(
                Path(str(target.canonical_path)), FileAccess.READ_ONLY
            )
            aliases = self.resource._aliases(target)
            self.authority.authorize(requirement, aliases)
            key = (path, follow)
            previous = self._targets.get(key)
            if previous is not None:
                previous.close()
            self._targets[key] = target
            return target
        except BaseException:
            target.close()
            raise

    @contextmanager
    def _target(self, path: Path, *, follow: bool = True) -> Iterator[HeldPath]:
        if self._closed:
            raise PermissionError("Memory filesystem operation has ended")
        self.resource._inside(path)
        target = self._targets.get((path, follow))
        if target is None and path in self._entries:
            entry = self._entry(path)
            try:
                if _identity(_held_status(entry)) != _identity(self._entries[path]):
                    raise PermissionError("Memory entry was replaced after preparation")
                yield entry
            finally:
                entry.close()
            return
        self.resource.require_current()
        if target is None:
            # Absence may be observed; a new object is never silently adopted.
            appeared = walk_anchored(
                self.resource._host, str(path), follow_final_symlink=follow
            )
            appeared.close()
            raise PermissionError("Memory route changed after preparation")
        target.require_current()
        yield target

    def _entry(self, path: Path) -> HeldPath:
        return walk_anchored(
            self._held[path.parent], f"/{path.name}", follow_final_symlink=False
        )

    def _decide(
        self, target: FilesystemPermissionObject, spelled: FilesystemPermissionObject
    ) -> None:
        self.authority.authorize(
            PermissionRequirement(object=target, level=PermissionLevel.READ),
            () if spelled == target else (spelled,),
        )

    def _hold_directory(self, path: Path, canonical: Path) -> None:
        self._decide(
            self.resource._object(canonical, FilesystemObjectExtent.EXACT),
            self.resource._object(path, FilesystemObjectExtent.EXACT),
        )
        with self._target(path) as entry, entry.borrow_descriptor() as descriptor:
            self._held[path] = HeldDirectoryAnchor(descriptor)

    def _prepare_reads(self) -> None:
        root = self.resource.root
        try:
            target = self._capture(root)
        except FileNotFoundError:
            return
        canonical = Path(str(target.canonical_path))
        with target.borrow_descriptor() as descriptor:
            self._held[root] = HeldDirectoryAnchor(descriptor)
        pending = [(root, canonical)]
        while pending:
            directory, canonical = pending.pop()
            with self._held[directory].borrow_descriptor() as descriptor:
                entries = _entries(descriptor)
            self._directories[directory] = tuple(entries)
            source = self.resource._object(canonical, FilesystemObjectExtent.EXACT)
            spelled = self.resource._object(directory, FilesystemObjectExtent.EXACT)
            together = all(map(self.authority.answers_for_entries, (source, spelled)))
            for name, observed in entries.items():
                path = directory / name
                if stat.S_ISLNK(observed.st_mode):
                    self._capture(path, follow=False)
                    if name.endswith(".md"):
                        self._capture(path)
                    continue
                self._entries[path] = observed
                if stat.S_ISDIR(observed.st_mode):
                    self._hold_directory(path, canonical / name)
                    pending.append((path, canonical / name))
                elif not together:
                    # A file has the source of its directory.
                    self._decide(_named(source, name), _named(spelled, name))
        self.resource.require_current()

    def read_text(self, path: Path) -> str:
        with self._target(path) as target:
            text = target.read_bytes(limit=sys.maxsize).decode("utf-8")
            target.require_current()
        for directory in path.parents:
            if directory in self._entries:
                with self._target(directory):
                    pass
        self.resource.require_current()
        return text

    def status(self, path: Path, *, follow_symlinks: bool = True) -> MemoryFileStatus:
        observed = self._entries.get(path)
        if observed is None or (path, follow_symlinks) in self._targets:
            with self._target(path, follow=follow_symlinks) as target:
                observed = _held_status(target)
        return MemoryFileStatus(
            directory=stat.S_ISDIR(observed.st_mode),
            regular_file=stat.S_ISREG(observed.st_mode),
            device=observed.st_dev,
            inode=observed.st_ino,
            mtime_ns=observed.st_mtime_ns,
            ctime_ns=observed.st_ctime_ns,
            size=observed.st_size,
            permissions=stat.S_IMODE(observed.st_mode),
        )

    def list_directory(self, path: Path) -> tuple[str, ...]:
        with self._target(path):
            return self._directories[path]

    def prepare_write_paths(self, paths: tuple[Path, ...]) -> None:
        candidates: set[Path] = set()
        for path in paths:
            self.resource._inside(path)
            candidates.add(path)
            parent = path.parent
            while parent != parent.parent:
                try:
                    existing = walk_anchored(self.resource._host, str(parent))
                except FileNotFoundError:
                    candidates.add(parent)
                    parent = parent.parent
                    continue
                existing.close()
                if (parent, True) not in self._targets and (
                    parent.is_relative_to(self.resource.root)
                    or self.resource.root.is_relative_to(parent)
                ):
                    self._capture(parent)
                break
        for path in sorted(candidates, key=lambda item: (len(item.parts), str(item))):
            try:
                target = self._capture(path, follow=False)
            except FileNotFoundError:
                canonical = self.resource._canonical_missing(path)
                aliases = ()
            else:
                canonical = Path(str(target.canonical_path))
                aliases = self.resource._aliases(target)
            requirement = self.resource._requirement(canonical, FileAccess.READ_WRITE)
            self.authority.authorize(requirement, aliases)
            self._planned[path] = requirement

    def _missing(self, path: Path) -> HeldMissingPath:
        self.resource.require_current()
        target = prepare_missing_anchored(self.resource._host, str(path))
        try:
            requirement = self.resource._requirement(
                Path(str(target.canonical_path)), FileAccess.READ_WRITE
            )
            if self._planned.get(path) != requirement:
                raise PermissionError("Prepared memory creation route changed")
            aliases = self.resource._aliases(target)
            self.authority.authorize(requirement, aliases)
            return target
        except BaseException:
            target.close()
            raise

    def _published(self, path: Path, identity: tuple[int, int]) -> None:
        published = self._capture(path, follow=False)
        if _identity(_held_status(published))[:2] != identity:
            raise PermissionError("Memory publication was replaced")
        self._capture(path)
        if path.parent in self._directories:
            self._directories[path.parent] = tuple(
                sorted(set((*self._directories[path.parent], path.name)))
            )

    def ensure_directory(self, path: Path) -> None:
        self.resource._inside(path)
        try:
            status = self.status(path)
        except FileNotFoundError:
            if path not in self._planned:
                raise PermissionError(
                    "Memory directory creation was not prepared"
                ) from None
            if (path.parent, True) not in self._targets:
                self.ensure_directory(path.parent)
            missing = self._missing(path)
            try:
                with missing.borrow_parent() as (parent, name):
                    missing.require_current()
                    os.mkdir(name, mode=0o755, dir_fd=parent)
                    created = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=parent,
                    )
                    try:
                        status = os.fstat(created)
                        identity = (status.st_dev, status.st_ino)
                    finally:
                        os.close(created)
                    _sync_directory(parent)
                if path == self.resource.root:
                    self.resource._root = walk_anchored(self.resource._host, str(path))
                self._published(path, identity)
                self._directories[path] = ()
            finally:
                missing.close()
            return
        if not status.directory:
            raise NotADirectoryError(str(path))

    def replace_text(self, path: Path, text: str) -> None:
        requirement = self._planned.get(path)
        if requirement is None:
            raise PermissionError("Memory write was not prepared")
        held = self._targets.get((path, False))
        target: HeldPath | HeldMissingPath = (
            self._missing(path) if held is None else held
        )
        try:
            target.require_current()
            actual = self.resource._requirement(
                Path(str(target.canonical_path)), FileAccess.READ_WRITE
            )
            if actual != requirement:
                raise PermissionError("Prepared memory write route changed")
            aliases = self.resource._aliases(target)
            self.authority.authorize(actual, aliases)
            with target.borrow_parent() as (parent, name):
                temporary = f".{name}.{token_hex(12)}.tmp"
                descriptor = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o644,
                    dir_fd=parent,
                )
                published = False
                try:
                    with os.fdopen(descriptor, "wb") as stream:
                        if held is not None:
                            with held.borrow_descriptor() as old:
                                os.fchmod(
                                    stream.fileno(), stat.S_IMODE(os.fstat(old).st_mode)
                                )
                        stream.write(text.encode("utf-8"))
                        stream.flush()
                        os.fsync(stream.fileno())
                        status = os.fstat(stream.fileno())
                        identity = (status.st_dev, status.st_ino)
                    target.require_current()
                    os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                    published = True
                    _sync_directory(parent)
                finally:
                    if not published:
                        os.unlink(temporary, dir_fd=parent)
            self._published(path, identity)
            self.resource.require_current()
        finally:
            if held is None:
                target.close()

    def unlink(self, path: Path) -> bool:
        self.prepare_write_paths((path,))
        target = self._targets.get((path, False))
        if target is None:
            return False
        target.require_current()
        with target.borrow_parent() as (parent, name):
            target.require_current()
            os.unlink(name, dir_fd=parent)
            _sync_directory(parent)
        for follow in (False, True):
            previous = self._targets.pop((path, follow), None)
            if previous is not None:
                previous.close()
        self._entries.pop(path, None)
        if path.parent in self._directories:
            self._directories[path.parent] = tuple(
                name for name in self._directories[path.parent] if name != path.name
            )
        self.resource.require_current()
        return True
