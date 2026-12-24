"""Download files retain acquired directories and authorize every written name.

Web downloads and email attachment downloads publish through this one authority
under `me.agentdir/downloads/`: one reserved basename per file, a numbered suffix
on collision, a staged write and an exclusive rename. Each step that creates or
publishes an entry is its own admission boundary and receives the verified route
that boundary granted; nothing below an admission verifies a route again.
"""

import os
from collections.abc import AsyncIterator
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
)
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemDirectoryPort,
    FilesystemEntryPort,
    FilesystemSourcePort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.verified_route import FilesystemAdmission, VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    PermissionRequirement,
)


class FilesystemWriteAuthority(Protocol):
    """What admits each named entry of a download at the moment it is written."""

    def admit_filesystem_routes(
        self,
        targets: tuple[FilesystemEntryPort, ...],
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AbstractAsyncContextManager[tuple[VerifiedRoute, ...]]: ...

    def admit_filesystem_route(
        self,
        target: FilesystemEntryPort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AbstractAsyncContextManager[VerifiedRoute]: ...

    def write_revision(self) -> object | None:
        """What the authority was decided from, or None when it keeps no revision."""
        ...


@dataclass(frozen=True)
class StepWriteAuthority:
    """A Step's own resolver as the authority of a download it writes itself."""

    ctx: StepKernelCtx

    def write_revision(self) -> object | None:
        return None

    @asynccontextmanager
    async def admit_filesystem_routes(
        self,
        targets: tuple[FilesystemEntryPort, ...],
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AsyncIterator[tuple[VerifiedRoute, ...]]:
        async with AsyncExitStack() as held:
            routes = [
                await held.enter_async_context(
                    self.ctx.admit_filesystem_route(
                        target, required_access=required_access, extent=extent
                    )
                )
                for target in targets
            ]
            yield tuple(routes)

    def admit_filesystem_route(
        self,
        target: FilesystemEntryPort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AbstractAsyncContextManager[VerifiedRoute]:
        return self.ctx.admit_filesystem_route(
            target, required_access=required_access, extent=extent
        )


def _same_directory(first: int, second: int) -> bool:
    left, right = os.fstat(first), os.fstat(second)
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


class DownloadDestinationAuthority(Protocol):
    """Prepare and revalidate the native directory used by a transfer."""

    def prepare_filesystem_target(
        self,
        path: str,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort: ...

    def prepare_filesystem_creation(self, path: str) -> FilesystemCreationPort: ...

    async def admit_filesystem(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> FilesystemAdmission: ...

    def admit_filesystem_route(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AbstractAsyncContextManager[VerifiedRoute]: ...


@dataclass
class DownloadDestination:
    """Preparation owns the ticket until an actual download takes its lease."""

    path: str
    requirement: PermissionRequirement
    aliases: tuple[FilesystemPermissionObject, ...]
    directory: FilesystemTargetPort | None
    creation: FilesystemCreationPort | None
    transferred: bool = False

    @classmethod
    async def prepare(
        cls, path: str, ctx: DownloadDestinationAuthority
    ) -> "DownloadDestination":
        try:
            return await cls._prepare_once(path, ctx)
        except FileExistsError:
            # A concurrent download created the missing directory before this
            # one admitted its creation; it is now reached as an existing target.
            return await cls._prepare_once(path, ctx)

    @classmethod
    async def _prepare_once(
        cls, path: str, ctx: DownloadDestinationAuthority
    ) -> "DownloadDestination":
        directory = None
        creation = None
        try:
            directory = ctx.prepare_filesystem_target(
                path, extent=FilesystemObjectExtent.DIRECTORY
            )
            entry = directory
        except FileNotFoundError:
            creation = ctx.prepare_filesystem_creation(path)
            entry = creation
        try:
            admission = await ctx.admit_filesystem(
                entry,
                required_access=FileAccess.READ_WRITE,
                extent=FilesystemObjectExtent.DIRECTORY,
            )
            return cls(
                path,
                admission.requirement,
                admission.refusal_aliases,
                directory,
                creation,
            )
        except BaseException:
            entry.close()
            raise

    def close(self) -> None:
        if not self.transferred:
            if self.directory is not None:
                self.directory.close()
            if self.creation is not None:
                self.creation.close()

    def refusal_aliases(self) -> FilesystemRefusalAliases:
        """The aliases the destination was admitted with, for the operator's card."""
        return ((self.requirement, self.aliases),)

    async def readmit(
        self, ctx: DownloadDestinationAuthority
    ) -> FilesystemRefusalAliases:
        """Admit the destination again once the approval wait has ended."""
        entry = self.directory if self.directory is not None else self.creation
        if entry is None:
            raise ValueError("Download destination has no acquired source")
        try:
            try:
                admission = await ctx.admit_filesystem(
                    entry,
                    required_access=FileAccess.READ_WRITE,
                    extent=FilesystemObjectExtent.DIRECTORY,
                )
            except FileExistsError:
                if self.creation is None or entry is not self.creation:
                    raise
                # A concurrent download created the directory since this one
                # was prepared; it is now reached as an existing target.
                self.creation.close()
                self.creation = None
                self.directory = ctx.prepare_filesystem_target(
                    self.path,
                    extent=FilesystemObjectExtent.DIRECTORY,
                    follow_final_symlink=False,
                )
                admission = await ctx.admit_filesystem(
                    self.directory,
                    required_access=FileAccess.READ_WRITE,
                    extent=FilesystemObjectExtent.DIRECTORY,
                )
        except BaseException:
            self.close()
            raise
        return ((self.requirement, admission.refusal_aliases),)

    async def acquire(self, ctx: DownloadDestinationAuthority) -> "DownloadDirectory":
        if self.transferred:
            raise PermissionError("Download destination lease was already transferred")
        directory = self.directory
        if directory is None:
            creation = self.creation
            if creation is None:
                raise ValueError("Download destination has no acquired source")
            try:
                async with ctx.admit_filesystem_route(
                    creation,
                    required_access=FileAccess.READ_WRITE,
                    extent=FilesystemObjectExtent.DIRECTORY,
                ) as route:
                    with creation.borrow_parent(route) as (parent, name):
                        os.mkdir(name, 0o700, dir_fd=parent)
                        descriptor = os.open(
                            name,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=parent,
                        )
                        try:
                            directory = creation.finish_creation(route, descriptor)
                        finally:
                            os.close(descriptor)
            except FileExistsError:
                # A concurrent download created the directory after this one
                # was prepared; it is reached as an existing directory, never
                # through a final symlink, and admitted below.
                directory = ctx.prepare_filesystem_target(
                    self.path,
                    extent=FilesystemObjectExtent.DIRECTORY,
                    follow_final_symlink=False,
                )
            self.directory = directory
        stack = ExitStack()
        try:
            async with ctx.admit_filesystem_route(
                directory,
                required_access=FileAccess.READ_WRITE,
                extent=FilesystemObjectExtent.DIRECTORY,
            ) as route:
                retained = directory.retain_directory(route.observation)
                stack.callback(retained.close)
                descriptor = stack.enter_context(retained.borrow_descriptor())
            directory.close()
            if self.creation is not None:
                self.creation.close()
            self.transferred = True
            return DownloadDirectory(self.path, retained, descriptor, stack)
        except BaseException:
            stack.close()
            raise


@dataclass
class DownloadDirectory:
    path: str
    target: FilesystemDirectoryPort
    descriptor: int
    resources: ExitStack

    def close(self) -> None:
        self.resources.close()

    async def reserve(
        self, filename: str, ctx: FilesystemWriteAuthority
    ) -> "DownloadFile":
        if not filename or Path(filename).name != filename or filename in {".", ".."}:
            raise ValueError("A download filename must be one ordinary basename")
        stem, suffix = Path(filename).stem, Path(filename).suffix
        index = 0
        while True:
            selected = filename if index == 0 else f"{stem}-{index}{suffix}"
            try:
                creation = self.target.prepare_creation(selected)
            except FileExistsError:
                index += 1
                continue
            try:
                async with ctx.admit_filesystem_route(
                    creation, required_access=FileAccess.READ_WRITE
                ) as route:
                    with creation.borrow_parent(route) as (parent, _name):
                        if not _same_directory(parent, self.descriptor):
                            raise PermissionError(
                                "Download filename changed its acquired directory"
                            )
                    with creation.create_descriptor(route, os.O_WRONLY) as descriptor:
                        target = creation.finish_creation(route, descriptor)
                return DownloadFile(self, selected, target)
            except FileExistsError:
                index += 1
            finally:
                creation.close()


@dataclass
class DownloadFile:
    directory: DownloadDirectory
    name: str
    target: FilesystemTargetPort
    committed: bool = False

    @property
    def path(self) -> Path:
        return Path(self.directory.path) / self.name

    async def stage(
        self, identifier: str, ctx: FilesystemWriteAuthority
    ) -> "DownloadStage":
        name = f".{self.name}.{identifier}.part"
        creation = self.directory.target.prepare_creation(name)
        resources = ExitStack()
        try:
            async with ctx.admit_filesystem_route(
                creation, required_access=FileAccess.READ_WRITE
            ) as route:
                with creation.borrow_parent(route) as (parent, _name):
                    if not _same_directory(parent, self.directory.descriptor):
                        raise PermissionError(
                            "Download staging changed its acquired directory"
                        )
                descriptor = resources.enter_context(
                    creation.create_descriptor(route, os.O_WRONLY)
                )
                target = creation.finish_creation(route, descriptor)
                resources.callback(target.close)
                stream = resources.enter_context(
                    os.fdopen(os.dup(descriptor), "wb", buffering=0)
                )
            return DownloadStage(self, name, target, stream, resources, ctx)
        except BaseException:
            resources.close()
            raise
        finally:
            creation.close()

    def close(self) -> None:
        try:
            if not self.committed:
                try:
                    self.target.discard(self.directory.descriptor)
                except (FileNotFoundError, PermissionError):
                    # A removed/replaced reservation is no longer ours to clean.
                    # This is descriptor-checked cleanup, not an inode CAS against
                    # external namespace mutation between verification and unlink.
                    pass
        finally:
            self.target.close()


@dataclass
class DownloadStage:
    destination: DownloadFile
    name: str
    target: FilesystemTargetPort
    stream: BinaryIO
    resources: ExitStack
    authority: FilesystemWriteAuthority
    committed: bool = False
    _authorized: object | None = None

    async def authorize_write(self) -> None:
        """Return only when the next synchronous write is authorized.

        The staging descriptor was opened through the anchored no-follow route
        and every write goes through it, so no write can reach another file.
        What can change while bytes stream is the permission itself: it is read
        as a revision, compared without waiting, and only a changed revision
        admits the route again, once. The compare and the caller's write
        share one event-loop turn, so a revocation that committed earlier is
        always observed before the byte it would have allowed.
        """
        while True:
            revision = self.authority.write_revision()
            if revision is not None and revision == self._authorized:
                return
            async with self.authority.admit_filesystem_route(
                self.target, required_access=FileAccess.READ_WRITE
            ):
                pass
            if revision is None:
                return
            self._authorized = revision

    async def commit(self, ctx: FilesystemWriteAuthority) -> None:
        async with ctx.admit_filesystem_routes(
            (self.target, self.destination.target),
            required_access=FileAccess.READ_WRITE,
        ) as (source_route, destination_route):
            self.stream.flush()
            with self.target.borrow_parent(source_route) as (source, source_name):
                with self.destination.target.borrow_parent(destination_route) as (
                    destination,
                    destination_name,
                ):
                    if not _same_directory(
                        source, self.destination.directory.descriptor
                    ) or not _same_directory(destination, source):
                        raise PermissionError(
                            "Download replacement changed its acquired directory"
                        )
                    os.replace(
                        source_name,
                        destination_name,
                        src_dir_fd=source,
                        dst_dir_fd=destination,
                    )
                    self.committed = True
                    self.destination.committed = True

    def close(self) -> None:
        try:
            if not self.committed:
                # Cleanup retains the entry identity and never follows another inode.
                try:
                    self.target.discard(self.destination.directory.descriptor)
                except FileNotFoundError:
                    pass
        finally:
            self.resources.close()
