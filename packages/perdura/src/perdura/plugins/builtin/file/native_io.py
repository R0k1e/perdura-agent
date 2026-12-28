"""Python I/O through authorized objects in the execution's held native view."""

import base64
import errno
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import AsyncExitStack, ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemParentEntryPort,
    FilesystemSourcePort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.file_content_capture import (
    DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES,
)
from perdura.abi.execution.file_io import FileIOAction, FileIORequest
from perdura.abi.execution.file_read_capture import looks_structured
from perdura.abi.execution.file_write_capture import WriteContentCaptureStatus
from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.sandbox_policy import (
    PROTECTED_HOME_FILES,
    one_spelling,
)
from perdura.abi.execution.verified_route import VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonValue, validate_json_value
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.permission import FileAction
from perdura.primitive.hash import sha256_hex_bytes
from perdura.primitive.identities import ContextId, InstanceId, RunId


@dataclass(frozen=True)
class HeldFile:
    descriptor: int | None
    path: str
    owner: tuple[InstanceId, ContextId, RunId | None]
    writable: bool
    identity: FilesystemIdentity
    native_identity: tuple[int, int] | None
    entry: FilesystemSourcePort
    parent: FilesystemParentEntryPort | None
    target: FilesystemTargetPort | None
    resources: ExitStack


_READ_ACTIONS = frozenset(
    {
        FileIOAction.READ,
        FileIOAction.STAT,
        FileIOAction.LSTAT,
        FileIOAction.SCANDIR,
        FileIOAction.READLINK,
        FileIOAction.SNAPSHOT,
        FileIOAction.SEEK,
        FileIOAction.CLOSE,
    }
)
_ENTRY_ACTIONS = frozenset(
    {
        FileIOAction.LSTAT,
        FileIOAction.READLINK,
        FileIOAction.SYMLINK,
        FileIOAction.PREPARE,
        FileIOAction.UNLINK,
        FileIOAction.RENAME,
    }
)


def _metadata(value: os.stat_result) -> dict[str, JsonValue]:
    return {
        "values": list(value),
        "attributes": {
            name: attribute
            for name in dir(value)
            if name.startswith("st_")
            and name not in os.stat_result.__match_args__
            and isinstance(attribute := getattr(value, name), (int, float))
        },
    }


def _capture(
    target: FilesystemTargetPort | None, route: VerifiedRoute | None
) -> dict[str, JsonValue]:
    if target is None:
        return {
            "status": WriteContentCaptureStatus.ABSENT.value,
            "text": None,
            "sha256": None,
        }
    if route is None:
        raise ValueError("A present file is captured through its verified route")
    with target.borrow_descriptor(route) as descriptor:
        information = os.fstat(descriptor)
    if not stat.S_ISREG(information.st_mode):
        return {
            "status": WriteContentCaptureStatus.NOT_A_REGULAR_FILE.value,
            "text": None,
            "sha256": None,
        }
    if information.st_size > DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES:
        return {
            "status": WriteContentCaptureStatus.OVER_THRESHOLD.value,
            "text": None,
            "sha256": None,
        }
    try:
        raw = target.read_bytes(route, limit=DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES)
    except ValueError:
        return {
            "status": WriteContentCaptureStatus.OVER_THRESHOLD.value,
            "text": None,
            "sha256": None,
        }
    return _captured_bytes(raw)


def _captured_bytes(raw: bytes) -> dict[str, JsonValue]:
    digest = sha256_hex_bytes(raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "status": WriteContentCaptureStatus.NOT_UTF8.value,
            "text": None,
            "sha256": digest,
        }
    return {
        "status": WriteContentCaptureStatus.CAPTURED.value,
        "text": text,
        "sha256": digest,
    }


@contextmanager
def _open_parent_entry(entry: FilesystemParentEntryPort, flags: int) -> Iterator[int]:
    information = entry.information()
    if information is None:
        raise FileNotFoundError(
            errno.ENOENT,
            "No file at the requested path",
            os.path.basename(entry.canonical_path),
        )
    with entry.borrow_parent() as (parent, name):
        descriptor = os.open(
            name, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent
        )
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, stat.S_IFMT(opened.st_mode)) != (
                information.st_dev,
                information.st_ino,
                stat.S_IFMT(information.st_mode),
            ):
                raise PermissionError(
                    "Namespace entry changed during descriptor acquisition"
                )
            yield descriptor
        finally:
            os.close(descriptor)


def _capture_parent(entry: FilesystemParentEntryPort) -> dict[str, JsonValue]:
    information = entry.information()
    status = (
        WriteContentCaptureStatus.ABSENT
        if information is None
        else WriteContentCaptureStatus.NOT_A_REGULAR_FILE
        if not stat.S_ISREG(information.st_mode)
        else WriteContentCaptureStatus.OVER_THRESHOLD
        if information.st_size > DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES
        else None
    )
    if status is not None:
        return {"status": status.value, "text": None, "sha256": None}
    with _open_parent_entry(entry, os.O_RDONLY) as descriptor:
        parts: list[bytes] = []
        position = 0
        while position <= DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES:
            part = os.pread(
                descriptor,
                min(65536, DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES + 1 - position),
                position,
            )
            if not part:
                break
            parts.append(part)
            position += len(part)
        after = entry.information()
        opened = os.fstat(descriptor)
        if after is None or (after.st_dev, after.st_ino) != (
            opened.st_dev,
            opened.st_ino,
        ):
            raise PermissionError("Namespace entry changed during content capture")
    if position > DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES:
        return {
            "status": WriteContentCaptureStatus.OVER_THRESHOLD.value,
            "text": None,
            "sha256": None,
        }
    return _captured_bytes(b"".join(parts))


# What code does through a file it opened. The opening was the call a person
# approved, so these neither ask nor check the file's permission again.
_HANDLE_ACTIONS = frozenset(
    {
        FileIOAction.READ,
        FileIOAction.WRITE,
        FileIOAction.SEEK,
        FileIOAction.STAT,
        FileIOAction.LSTAT,
        FileIOAction.SNAPSHOT,
        FileIOAction.TRUNCATE,
    }
)


def _read_up_to_threshold(descriptor: int) -> bytes | None:
    parts: list[bytes] = []
    position = 0
    while position <= DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES:
        part = os.pread(
            descriptor,
            min(65536, DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES + 1 - position),
            position,
        )
        if not part:
            break
        parts.append(part)
        position += len(part)
    if position > DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES:
        return None
    return b"".join(parts)


def _capture_handle(held: "HeldFile", descriptor: int) -> dict[str, JsonValue]:
    """The content of an opened file, read through that same file."""

    information = os.fstat(descriptor)
    status = (
        WriteContentCaptureStatus.NOT_A_REGULAR_FILE
        if not stat.S_ISREG(information.st_mode)
        else WriteContentCaptureStatus.OVER_THRESHOLD
        if information.st_size > DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES
        else None
    )
    if status is not None:
        return {"status": status.value, "text": None, "sha256": None}
    if held.writable:
        # A file opened only for writing cannot be read: read the same file
        # again by its path, and only if the path still names it.
        reader = os.open(held.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            again = os.fstat(reader)
            if (again.st_dev, again.st_ino) != (
                information.st_dev,
                information.st_ino,
            ):
                raise PermissionError("The opened file no longer has its path")
            raw = _read_up_to_threshold(reader)
        finally:
            os.close(reader)
    else:
        raw = _read_up_to_threshold(descriptor)
    if raw is None:
        return {
            "status": WriteContentCaptureStatus.OVER_THRESHOLD.value,
            "text": None,
            "sha256": None,
        }
    return _captured_bytes(raw)


def _reads_no_credential(
    request: FileIORequest, canonical: str, *, write: bool, missing: bool
) -> bool:
    """Whether a call learns of one credential file only whether it is there.

    Libraries look for `~/.netrc` before every request, so the look asks
    nobody. Reading the content of a file that is there, and any write, asks.
    """

    if write or not (
        request.action in {FileIOAction.STAT, FileIOAction.LSTAT, FileIOAction.READLINK}
        or (request.action is FileIOAction.OPEN and missing)
    ):
        return False
    wanted = one_spelling(canonical)
    home = Path.home()
    return any(
        wanted in {one_spelling(str(path)), one_spelling(os.path.realpath(path))}
        for path in (home / file.path for file in PROTECTED_HOME_FILES)
    )


def _credential_presence(action: FileIOAction, canonical: str) -> JsonValue:
    """What a look at one credential file finds, never its content."""

    try:
        if action is FileIOAction.READLINK:
            return os.readlink(canonical)
        if action is FileIOAction.OPEN:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))
        return _metadata(os.lstat(canonical))
    except OSError as error:
        return {"errno": error.errno, "message": error.strerror}


def _entry_identity(entry: FilesystemParentEntryPort) -> tuple[int, int] | None:
    information = entry.information()
    return None if information is None else (information.st_dev, information.st_ino)


class HostFileIO:
    def __init__(self) -> None:
        self._files: dict[int, HeldFile] = {}
        self._next = 0

    def _close(self, ticket: int, held: HeldFile) -> None:
        try:
            if held.descriptor is not None:
                os.close(held.descriptor)
        finally:
            try:
                held.resources.close()
            finally:
                del self._files[ticket]

    async def execute(self, request: FileIORequest, ctx: StepKernelCtx) -> JsonValue:
        prepared = await self.prepare(request, ctx)
        try:
            await ctx.require_permissions(
                prepared.requirements,
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                refusal_aliases=prepared.refusal_aliases,
            )
            value = await prepared.invoke(ctx)
            return validate_json_value(value, location="HostFileIO.result")
        finally:
            prepared.close()

    async def prepare(
        self, request: FileIORequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        # Code has no Run: what it opens is its process's, until that ends.
        owner = (ctx.instance_id, ctx.context_id, ctx.run_id)
        held = None
        if request.descriptor is not None:
            held = self._files.get(request.descriptor)
            if held is None or held.owner != owner or held.path != request.path:
                raise PermissionError(
                    errno.EBADF,
                    "File handle belongs to another execution or path",
                    request.path,
                )
        if request.action is FileIOAction.CLOSE:
            if held is None or request.descriptor is None:
                raise ValueError("Close requires an open descriptor")
            closing_handle = held

            async def close_handle(
                value: FileIORequest, current: StepKernelCtx
            ) -> JsonValue:
                current_owner = (
                    current.instance_id,
                    current.context_id,
                    current.run_id,
                )
                ticket = value.descriptor
                if (
                    current_owner != owner
                    or ticket is None
                    or self._files.get(ticket) is not closing_handle
                ):
                    raise PermissionError("File handle lease ended before close")
                self._close(ticket, closing_handle)
                return None

            return PreparedEffect(
                provider_input=request, _execute=close_handle, requirements=()
            )
        write = request.action not in _READ_ACTIONS
        if request.action is FileIOAction.OPEN:
            write = bool(
                request.flags
                & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            )
        if held is not None:
            if request.action in {FileIOAction.OPEN, FileIOAction.PREPARE}:
                raise PermissionError(
                    "An open handle cannot authorize a new acquisition"
                )
            if write and not held.writable:
                raise PermissionError(
                    errno.EACCES,
                    "Read-only handle cannot authorize mutation",
                    request.path,
                )
            if held.descriptor is not None and request.action not in {
                FileIOAction.READ,
                FileIOAction.WRITE,
                FileIOAction.SEEK,
                FileIOAction.STAT,
                FileIOAction.LSTAT,
                FileIOAction.SNAPSHOT,
                FileIOAction.TRUNCATE,
            }:
                raise PermissionError(
                    "An open file cannot authorize a namespace effect"
                )
        if (
            held is not None
            and held.descriptor is not None
            and owner[2] is None
            and request.action in _HANDLE_ACTIONS
        ):
            return self._prepare_on_handle(request, owner, held)
        access = FileAccess.READ_WRITE if write else FileAccess.READ_ONLY
        # Missing paths and held handles have no prepared directory target.
        extent = FilesystemObjectExtent.EXACT
        leases = ExitStack()
        try:
            existing: FilesystemTargetPort | None
            creation: FilesystemCreationPort | None = None
            if held is None:
                # One extent for this call: prepare accepts it, then the
                # requirement, aliases, and live recheck use that same value.
                prepared_extent = (
                    FilesystemObjectExtent.DIRECTORY
                    if request.action is FileIOAction.SCANDIR
                    else FilesystemObjectExtent.EXACT
                )
                try:
                    existing = await ctx.prepare_file_service_target(
                        request.path,
                        required_access=access,
                        extent=prepared_extent,
                        follow_final_symlink=request.action not in _ENTRY_ACTIONS
                        and not (
                            request.action is FileIOAction.SNAPSHOT
                            and held is not None
                            and held.descriptor is None
                        ),
                    )
                    leases.callback(existing.close)
                    target: FilesystemSourcePort = existing
                    extent = prepared_extent
                except FileNotFoundError:
                    creation = await ctx.prepare_file_service_creation(
                        request.path, required_access=access
                    )
                    leases.callback(creation.close)
                    existing = None
                    target = creation
            else:
                target = held.entry
                existing = held.target if held.parent is None else None
                if (
                    held.parent is not None
                    and _entry_identity(held.parent) != held.native_identity
                ):
                    raise PermissionError(
                        "Namespace ticket entry changed outside its declared mutation"
                    )
            destination: FilesystemSourcePort | None = None
            destination_held: HeldFile | None = None
            if request.action is FileIOAction.RENAME:
                if (
                    request.destination is None
                    or request.destination_descriptor is None
                ):
                    raise ValueError("Rename requires an authorized destination handle")
                destination_held = self._files.get(request.destination_descriptor)
                if (
                    destination_held is None
                    or destination_held.owner != owner
                    or destination_held.path != request.destination
                    or not destination_held.writable
                    or destination_held.descriptor is not None
                ):
                    raise PermissionError(
                        "Destination handle belongs to another execution or path"
                    )
                if destination_held.parent is None:
                    raise PermissionError(
                        "Destination ticket has no retained namespace entry"
                    )
                destination = destination_held.entry
                if (
                    _entry_identity(destination_held.parent)
                    != destination_held.native_identity
                ):
                    raise PermissionError(
                        "Destination ticket entry changed outside its declared mutation"
                    )
            admission = await ctx.admit_filesystem(
                target, required_access=access, extent=extent
            )
            requirements = [admission.requirement]
            refusal_aliases = [(admission.requirement, admission.refusal_aliases)]
            canonical = target.canonical_path
            if held is None and _reads_no_credential(
                request, canonical, write=write, missing=existing is None
            ):

                async def look(value: FileIORequest, _: StepKernelCtx) -> JsonValue:
                    return _credential_presence(value.action, canonical)

                return PreparedEffect(
                    provider_input=request,
                    _execute=look,
                    requirements=(),
                    _close=leases.close,
                )
            if destination is not None:
                destination_admission = await ctx.admit_filesystem(
                    destination, required_access=FileAccess.READ_WRITE
                )
                requirements.append(destination_admission.requirement)
                refusal_aliases.append(
                    (
                        destination_admission.requirement,
                        destination_admission.refusal_aliases,
                    )
                )
            operation_id = ctx.operation_id

            async def invoke(value: FileIORequest, current: StepKernelCtx) -> JsonValue:
                if (
                    current.instance_id,
                    current.context_id,
                    current.run_id,
                ) != owner or current.operation_id != operation_id:
                    raise PermissionError(
                        "Prepared file effect belongs to another invocation"
                    )
                if (
                    value.descriptor is not None
                    and self._files.get(value.descriptor) is not held
                ):
                    raise PermissionError("File handle lease ended before effect")
                if (
                    held is not None
                    and held.parent is not None
                    and _entry_identity(held.parent) != held.native_identity
                ):
                    raise PermissionError(
                        "Namespace ticket entry changed while its effect awaited admission"
                    )
                if destination is not None and value.destination_descriptor is not None:
                    current_destination = self._files.get(value.destination_descriptor)
                    if (
                        current_destination is None
                        or current_destination is not destination_held
                        or current_destination.parent is None
                        or _entry_identity(current_destination.parent)
                        != current_destination.native_identity
                    ):
                        raise PermissionError(
                            "Destination ticket changed while its effect awaited admission"
                        )
                async with AsyncExitStack() as policies:
                    route = await policies.enter_async_context(
                        current.admit_filesystem_route(
                            target, required_access=access, extent=extent
                        )
                    )
                    if destination is not None:
                        await policies.enter_async_context(
                            current.admit_filesystem_route(
                                destination, required_access=FileAccess.READ_WRITE
                            )
                        )
                    try:
                        return self._execute(
                            value,
                            owner,
                            held,
                            target,
                            existing,
                            creation,
                            destination,
                            route,
                            write,
                            leases,
                        )
                    except PermissionError:
                        raise
                    except OSError as error:
                        return {"errno": error.errno, "message": error.strerror}

            return PreparedEffect(
                provider_input=request,
                _execute=invoke,
                requirements=tuple(requirements),
                ownership=ctx.filesystem_ownership,
                refusal_aliases=tuple(refusal_aliases),
                _close=leases.close,
                # Code keeps what it opens: its card says how long.
                display=FileAction(path=request.path)
                if owner[2] is None and request.action is FileIOAction.OPEN
                else None,
                # The bytes of a Python write come after its open.
                needs_its_code=held is not None
                or request.action in {FileIOAction.OPEN, FileIOAction.PREPARE},
            )
        except BaseException:
            leases.close()
            raise

    def _prepare_on_handle(
        self,
        request: FileIORequest,
        owner: tuple[InstanceId, ContextId, RunId | None],
        held: HeldFile,
    ) -> PreparedEffectPort:
        """One operation of code on a file it opened, under that opening."""

        ticket = request.descriptor
        descriptor = held.descriptor
        if ticket is None or descriptor is None:
            raise ValueError("An operation on an opened file names that file")

        async def invoke(value: FileIORequest, current: StepKernelCtx) -> JsonValue:
            if (
                (current.instance_id, current.context_id, current.run_id) != owner
                or value != request
                or self._files.get(ticket) is not held
            ):
                raise PermissionError("The opened file belongs to another execution")
            action = value.action
            try:
                if action is FileIOAction.READ:
                    return base64.b64encode(os.read(descriptor, value.count)).decode(
                        "ascii"
                    )
                if action is FileIOAction.WRITE:
                    return os.write(
                        descriptor, base64.b64decode(value.content, validate=True)
                    )
                if action is FileIOAction.SEEK:
                    return os.lseek(descriptor, value.offset, value.whence)
                if action is FileIOAction.TRUNCATE:
                    os.ftruncate(descriptor, value.offset)
                    return None
                if action is FileIOAction.SNAPSHOT:
                    return _capture_handle(held, descriptor)
                return _metadata(os.fstat(descriptor))
            except PermissionError:
                raise
            except OSError as error:
                return {"errno": error.errno, "message": error.strerror}

        return PreparedEffect(provider_input=request, _execute=invoke, requirements=())

    def _execute(
        self,
        request: FileIORequest,
        owner: tuple[InstanceId, ContextId, RunId | None],
        held: HeldFile | None,
        target: FilesystemSourcePort,
        existing: FilesystemTargetPort | None,
        creation: FilesystemCreationPort | None,
        destination: FilesystemSourcePort | None,
        route: VerifiedRoute,
        write: bool,
        leases: ExitStack,
    ) -> JsonValue:
        action = request.action
        if action is FileIOAction.PREPARE:
            if existing is not None:
                parent_entry = existing.retain_parent(route.observation)
            elif creation is not None:
                parent_entry = creation.retain_parent(route.observation)
            else:
                raise ValueError("Namespace preparation has no selected native entry")
            leases.callback(parent_entry.close)
            native_identity = _entry_identity(parent_entry)
            before = _capture(existing, route if existing is not None else None)
            self._next += 1
            ticket = self._next
            self._files[ticket] = HeldFile(
                None,
                request.path,
                owner,
                True,
                target.identity,
                native_identity,
                parent_entry,
                parent_entry,
                existing,
                leases.pop_all(),
            )
            return {"descriptor": ticket, "before": before}
        if action is FileIOAction.OPEN:
            before = _capture(existing, route) if write else None
            if existing is not None:
                if request.flags & os.O_CREAT and request.flags & os.O_EXCL:
                    raise FileExistsError(request.path)
                lease = existing.open_descriptor(
                    route, request.flags & ~(os.O_CREAT | os.O_EXCL | os.O_TRUNC)
                )
                opened_target = existing
            else:
                if creation is None or not request.flags & os.O_CREAT:
                    raise FileNotFoundError(
                        errno.ENOENT, os.strerror(errno.ENOENT), request.path
                    )
                lease = creation.create_descriptor(
                    route, request.flags & ~os.O_TRUNC, request.mode
                )
            with lease as acquired:
                if creation is not None:
                    opened_target = creation.finish_creation(route, acquired)
                    leases.callback(opened_target.close)
                descriptor = os.dup(acquired)
            try:
                information = os.fstat(descriptor)
                read = None
                if not write:
                    if existing is None:
                        raise FileNotFoundError(
                            errno.ENOENT, os.strerror(errno.ENOENT), request.path
                        )
                    raw = existing.read_bytes(route, limit=sys.maxsize)
                    read = {
                        "content_hash": sha256_hex_bytes(raw),
                        "structured": looks_structured(raw),
                        "byte_size": len(raw),
                    }
                self._next += 1
                ticket = self._next
                self._files[ticket] = HeldFile(
                    descriptor,
                    request.path,
                    owner,
                    write,
                    target.identity,
                    (information.st_dev, information.st_ino),
                    opened_target,
                    None,
                    opened_target,
                    leases.pop_all(),
                )
                return {"descriptor": ticket, "before": before, "read": read}
            except BaseException:
                os.close(descriptor)
                raise
        descriptor = None if held is None else held.descriptor
        if action is FileIOAction.SNAPSHOT:
            return (
                _capture_parent(held.parent)
                if held is not None and held.parent is not None
                else _capture(existing, route if existing is not None else None)
            )
        if action is FileIOAction.READ:
            if descriptor is None:
                raise ValueError("Read requires an open file handle")
            return base64.b64encode(os.read(descriptor, request.count)).decode("ascii")
        if action is FileIOAction.WRITE:
            if descriptor is None:
                raise ValueError("Write requires an open file handle")
            return os.write(
                descriptor, base64.b64decode(request.content, validate=True)
            )
        if action is FileIOAction.SEEK:
            if descriptor is None:
                raise ValueError("Seek requires an open file handle")
            return os.lseek(descriptor, request.offset, request.whence)
        if action in {FileIOAction.STAT, FileIOAction.LSTAT}:
            if descriptor is not None:
                return _metadata(os.fstat(descriptor))
            if held is not None and held.parent is not None:
                information = held.parent.information()
                if information is None:
                    raise FileNotFoundError(
                        errno.ENOENT, os.strerror(errno.ENOENT), request.path
                    )
                return _metadata(information)
            if existing is None:
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), request.path
                )
            with existing.borrow_descriptor(route) as metadata_descriptor:
                return _metadata(os.fstat(metadata_descriptor))
        if action is FileIOAction.SCANDIR:
            if held is not None and held.parent is not None:
                directory_lease = _open_parent_entry(
                    held.parent, os.O_RDONLY | os.O_DIRECTORY
                )
            elif existing is not None:
                directory_lease = existing.open_descriptor(
                    route, os.O_RDONLY | os.O_DIRECTORY
                )
            else:
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), request.path
                )
            with directory_lease as directory:
                with os.scandir(directory) as entries:
                    return [
                        {
                            "name": entry.name,
                            "mode": entry.stat(follow_symlinks=False).st_mode,
                        }
                        for entry in entries
                    ]
        if action in {
            FileIOAction.CHMOD,
            FileIOAction.CHFLAGS,
            FileIOAction.UTIME,
            FileIOAction.TRUNCATE,
        }:
            flags = os.O_WRONLY if action is FileIOAction.TRUNCATE else os.O_RDONLY
            if held is not None and held.parent is not None:
                descriptor_lease = _open_parent_entry(held.parent, flags)
            elif existing is not None:
                descriptor_lease = existing.open_descriptor(route, flags)
            else:
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), request.path
                )
            with descriptor_lease as acquired:
                effect_descriptor = acquired if descriptor is None else descriptor
                if action is FileIOAction.TRUNCATE:
                    os.ftruncate(effect_descriptor, request.offset)
                elif action is FileIOAction.CHMOD:
                    os.fchmod(effect_descriptor, request.mode)
                elif action is FileIOAction.CHFLAGS:
                    change_flags = getattr(os, "fchflags", None)
                    if not callable(change_flags):
                        raise OSError(errno.ENOTSUP, "File flags are unavailable")
                    change_flags(effect_descriptor, request.mode)
                elif request.ns is not None:
                    os.utime(effect_descriptor, ns=request.ns)
                else:
                    os.utime(effect_descriptor, request.times)
            return None
        if held is not None and held.parent is not None:
            parent_lease = held.parent.borrow_parent()
        elif existing is not None:
            parent_lease = existing.borrow_parent(route)
        elif creation is not None:
            parent_lease = creation.borrow_parent(route)
        else:
            raise ValueError("Namespace action has no selected native entry")
        with parent_lease as (parent, name):
            if action is FileIOAction.READLINK:
                return os.readlink(name, dir_fd=parent)
            if action is FileIOAction.SYMLINK:
                os.symlink(request.content, name, dir_fd=parent)
            elif action is FileIOAction.MKDIR:
                os.mkdir(name, request.mode, dir_fd=parent)
            elif action is FileIOAction.UNLINK:
                os.unlink(name, dir_fd=parent)
            elif action is FileIOAction.RMDIR:
                os.rmdir(name, dir_fd=parent)
            elif action is FileIOAction.RENAME:
                if destination is None or request.destination_descriptor is None:
                    raise ValueError("Rename requires a held destination")
                destination_held = self._files[request.destination_descriptor]
                if destination_held.parent is None:
                    raise ValueError("Destination ticket lost its retained parent")
                with destination_held.parent.borrow_parent() as (
                    target_parent,
                    target_name,
                ):
                    os.replace(
                        name, target_name, src_dir_fd=parent, dst_dir_fd=target_parent
                    )
                    if request.destination_descriptor is not None:
                        destination_held = self._files[request.destination_descriptor]
                        if destination_held.parent is None:
                            raise ValueError(
                                "Destination ticket lost its retained parent"
                            )
                        self._files[request.destination_descriptor] = replace(
                            destination_held,
                            native_identity=_entry_identity(destination_held.parent),
                        )
            else:
                raise ValueError(f"Unsupported file I/O action: {action}")
            if request.descriptor is not None and held is not None:
                if held.parent is None:
                    raise ValueError("Namespace ticket lost its retained parent")
                native_identity = _entry_identity(held.parent)
                self._files[request.descriptor] = replace(
                    held, native_identity=native_identity
                )
        return None

    def release(self, context_id: ContextId, run_id: RunId | None = None) -> None:
        for ticket, held in tuple(self._files.items()):
            if held.owner[1] == context_id and (
                run_id is None or held.owner[2] == run_id
            ):
                self._close(ticket, held)

    def release_code(self, context_id: ContextId) -> None:
        for ticket, held in tuple(self._files.items()):
            if held.owner[1] == context_id and held.owner[2] is None:
                self._close(ticket, held)

    def close(self) -> None:
        for ticket, held in tuple(self._files.items()):
            self._close(ticket, held)
