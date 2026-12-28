"""Native fast path and Host-backed Python file objects for profile misses."""

from __future__ import annotations

import _io
import base64
import builtins
import io
import os
import shutil
import stat as stat_mode
import sys
from collections.abc import Buffer, Callable
from typing import Protocol

import greenback
from perdura.abi.execution.file_content_capture import FileContentCapture
from perdura.abi.execution.file_io import FileIOAction, FileIORequest
from perdura.abi.execution.file_read_capture import FILE_READ_OP_OPEN_READ
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    FILE_WRITE_OP_RENAME,
    FILE_WRITE_OP_RMTREE,
    FILE_WRITE_OP_UNLINK,
)
from perdura.abi.execution.syscall import OperationFailed, SyscallErrorCategory
from perdura.abi.json import JsonValue
from perdura.infra.runtime.sandbox.code_run_protocol import CODE_RUN_FILENAME_PREFIX
from perdura.infra.runtime.sandbox.deadline_stop import (
    AGENT_CODE_FILENAME,
    FrameOwner,
    nearest_frame_owner,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import sys_call


class ProfileCheck(Protocol):
    def __call__(
        self,
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        is_write: bool,
    ) -> None:
        del path, is_write


class RemoteFile(io.RawIOBase):
    def __init__(
        self, owner: PythonFileIO, path: str, descriptor: int, flags: int
    ) -> None:
        super().__init__()
        self.owner = owner
        self.name = path
        self.descriptor = descriptor
        self.flags = flags

    def readable(self) -> bool:
        return not self.flags & os.O_WRONLY

    def writable(self) -> bool:
        return bool(self.flags & (os.O_WRONLY | os.O_RDWR))

    def seekable(self) -> bool:
        return True

    def fileno(self) -> int:
        self._checkClosed()
        return self.descriptor

    def readinto(self, buffer: Buffer) -> int:
        self._checkClosed()
        view = memoryview(buffer).cast("B")
        raw = self.owner.call(
            FileIOAction.READ,
            self.name,
            descriptor=-self.descriptor,
            count=min(len(view), 1_048_576),
        )
        if not isinstance(raw, str):
            raise RuntimeError("Host read returned invalid bytes")
        data = base64.b64decode(raw, validate=True)
        view[: len(data)] = data
        return len(data)

    def write(self, buffer: Buffer) -> int:
        self._checkClosed()
        data = memoryview(buffer).cast("B")[:1_048_576]
        before = self.owner.before_write(self.name)
        value = self.owner.call(
            FileIOAction.WRITE,
            self.name,
            descriptor=-self.descriptor,
            content=base64.b64encode(data).decode("ascii"),
        )
        if not isinstance(value, int):
            raise RuntimeError("Host write returned invalid length")
        self.owner.record_write(self.name, before)
        return value

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        self._checkClosed()
        value = self.owner.call(
            FileIOAction.SEEK,
            self.name,
            descriptor=-self.descriptor,
            offset=offset,
            whence=whence,
        )
        if not isinstance(value, int):
            raise RuntimeError("Host seek returned invalid offset")
        return value

    def tell(self) -> int:
        return self.seek(0, os.SEEK_CUR)

    def truncate(self, size: int | None = None) -> int:
        self._checkClosed()
        value = self.tell() if size is None else size
        before = self.owner.before_write(self.name)
        self.owner.call(
            FileIOAction.TRUNCATE, self.name, descriptor=-self.descriptor, offset=value
        )
        self.owner.record_write(self.name, before)
        return value

    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            self.owner.call(FileIOAction.CLOSE, self.name, descriptor=-self.descriptor)
            self.owner.files.pop(self.descriptor, None)


class PythonFileIO:
    def __init__(self, ctx: SandboxProcessContext, check: ProfileCheck) -> None:
        self.ctx = ctx
        self.check = check
        self.files: dict[int, RemoteFile] = {}

    def remote(
        self, path: str | bytes | os.PathLike[str] | os.PathLike[bytes], write: bool
    ) -> bool:
        if not self.ctx.in_agent_exec or self.ctx._write_capture_suppressed:
            return False
        if (
            nearest_frame_owner(
                sys._getframe(2),
                ignored_filenames=(__file__,),
                agent_filename_prefix=(AGENT_CODE_FILENAME, CODE_RUN_FILENAME_PREFIX),
            )
            is not FrameOwner.AGENT
        ):
            return False
        self.ctx._write_capture_suppressed = True
        try:
            self.check(path, is_write=write)
        except PermissionError:
            return True
        finally:
            self.ctx._write_capture_suppressed = False
        return False

    def refuse_relative(self, name: str, dir_fd: int | None) -> None:
        """Refuse a path beside a directory descriptor: no check judges that path.

        The checks resolve a path against the work directory, and the descriptor
        makes the system resolve it against another one. The runtime's own calls,
        `shutil.rmtree`'s descent among them, are suppressed and stay allowed.
        """

        if dir_fd is not None and self.ctx.write_capture_active():
            raise PermissionError(
                f"{name}: dir_fd-relative calls are refused; dir_fd={dir_fd!r}; "
                "name the whole path instead"
            )

    def refuse_directory_descriptor(self, name: str, target: object) -> None:
        """Refuse to change a directory through a descriptor opened to read it.

        Changing it by path is checked as a write; opening it was checked as a
        read only.
        """

        if (
            isinstance(target, int)
            and target not in self.files
            and self.ctx.write_capture_active()
            and stat_mode.S_ISDIR(os.fstat(target).st_mode)
        ):
            raise PermissionError(
                f"{name}: a directory is not changed by its descriptor; "
                f"descriptor={target!r}; name its path instead"
            )

    def canonical(self, path: str) -> str:
        previously_suppressed = self.ctx._write_capture_suppressed
        self.ctx._write_capture_suppressed = True
        try:
            return os.path.realpath(path)
        finally:
            self.ctx._write_capture_suppressed = previously_suppressed

    def absolute(
        self, path: str | bytes | os.PathLike[str] | os.PathLike[bytes]
    ) -> str:
        return os.path.abspath(os.path.join(self.ctx.workdir, os.fsdecode(path)))

    def call(
        self,
        action: FileIOAction,
        path: str,
        *,
        descriptor: int | None = None,
        flags: int = 0,
        mode: int = 0o666,
        count: int = 65536,
        content: str = "",
        offset: int = 0,
        whence: int = 0,
        destination: str | None = None,
        destination_descriptor: int | None = None,
        times: tuple[float, float] | None = None,
        ns: tuple[int, int] | None = None,
    ) -> JsonValue:
        request = FileIORequest(
            action=action,
            path=path,
            descriptor=descriptor,
            flags=flags,
            mode=mode,
            count=count,
            content=content,
            offset=offset,
            whence=whence,
            destination=destination,
            destination_descriptor=destination_descriptor,
            times=times,
            ns=ns,
        )
        try:
            value = greenback.await_(
                sys_call(self.ctx, "file.python_io", request.model_dump(mode="json"))
            )
        except OperationFailed as error:
            if error.error.category is SyscallErrorCategory.POLICY:
                raise PermissionError(13, error.error.agent_sentence, path) from error
            raise
        if isinstance(value, dict) and isinstance(value.get("errno"), int):
            raise OSError(
                value["errno"], str(value.get("message", "File I/O failed")), path
            )
        return value

    def snapshot(self, path: str, descriptor: int) -> FileContentCapture:
        value = self.call(FileIOAction.SNAPSHOT, path, descriptor=descriptor)
        if not isinstance(value, dict) or not isinstance(value.get("status"), str):
            raise RuntimeError("Host capture returned invalid content evidence")
        return FileContentCapture.model_validate(value)

    def before_write(self, path: str) -> FileContentCapture:
        remote = next(file for file in self.files.values() if file.name == path)
        before = self.snapshot(path, -remote.descriptor)
        self.ctx.authorize_write_before_mutation(
            path=self.canonical(path),
            before_status=before.status,
            before_sha256=before.sha256,
        )
        return before

    def record_write(self, path: str, before: FileContentCapture) -> None:
        remote = next(file for file in self.files.values() if file.name == path)
        after = self.snapshot(path, -remote.descriptor)
        self.ctx.record_completed_write(
            op_name=FILE_WRITE_OP_OPEN_WRITE,
            path=self.canonical(path),
            before_status=before.status,
            before_text=before.text,
            before_sha256=before.sha256,
            after_status=after.status,
            after_text=after.text,
            after_sha256=after.sha256,
        )

    def prepare_mutation(self, path: str) -> tuple[int, FileContentCapture]:
        value = self.call(FileIOAction.PREPARE, path)
        if not isinstance(value, dict):
            raise RuntimeError("Host preparation returned invalid evidence")
        ticket, before = value.get("descriptor"), value.get("before")
        if not isinstance(ticket, int) or not isinstance(before, dict):
            raise RuntimeError("Host preparation omitted its descriptor or evidence")
        captured = FileContentCapture.model_validate(before)
        try:
            self.ctx.authorize_write_before_mutation(
                path=self.canonical(path),
                before_status=captured.status,
                before_sha256=captured.sha256,
            )
        except BaseException:
            self.call(FileIOAction.CLOSE, path, descriptor=ticket)
            raise
        return ticket, captured

    def record_mutation(
        self,
        action: str,
        path: str,
        ticket: int,
        before: FileContentCapture,
    ) -> None:
        after = self.snapshot(path, ticket)
        self.ctx.record_completed_write(
            op_name=action,
            path=self.canonical(path),
            before_status=before.status,
            before_text=before.text,
            before_sha256=before.sha256,
            after_status=after.status,
            after_text=after.text,
            after_sha256=after.sha256,
        )

    def open_descriptor(self, path: str, flags: int, mode: int) -> RemoteFile:
        value = self.call(FileIOAction.OPEN, path, flags=flags, mode=mode)
        if not isinstance(value, dict) or not isinstance(value.get("descriptor"), int):
            raise RuntimeError("Host open returned invalid descriptor")
        descriptor = value.get("descriptor")
        if not isinstance(descriptor, int):
            raise RuntimeError("Host open returned invalid descriptor identity")
        file = RemoteFile(self, path, -descriptor, flags)
        self.files[-descriptor] = file
        if flags & (os.O_WRONLY | os.O_RDWR):
            before = value.get("before")
            if not isinstance(before, dict) or not isinstance(
                before.get("status"), str
            ):
                file.close()
                raise RuntimeError("Host open omitted before-content evidence")
            try:
                captured = FileContentCapture.model_validate(before)
                self.ctx.authorize_write_before_mutation(
                    path=self.canonical(path),
                    before_status=captured.status,
                    before_sha256=captured.sha256,
                )
                if flags & os.O_TRUNC:
                    self.call(
                        FileIOAction.TRUNCATE, path, descriptor=descriptor, offset=0
                    )
                    self.record_write(path, captured)
            except BaseException:
                file.close()
                raise
        elif self.ctx.read_capture_active():
            try:
                read = value.get("read")
                if not isinstance(read, dict):
                    raise RuntimeError("Host open omitted read-content evidence")
                content_hash, byte_size = (
                    read.get("content_hash"),
                    read.get("byte_size"),
                )
                structured = read.get("structured")
                if (
                    not isinstance(content_hash, str)
                    or not isinstance(byte_size, int)
                    or not isinstance(structured, bool)
                ):
                    raise RuntimeError(
                        "Host open returned invalid read-content evidence"
                    )
                self.ctx.record_captured_read(
                    op_name=FILE_READ_OP_OPEN_READ,
                    path=self.canonical(path),
                    content_hash=content_hash,
                    byte_size=byte_size,
                    structured=structured,
                )
            except BaseException:
                file.close()
                raise
        return file


class RemoteEntry:
    def __init__(
        self, owner: PythonFileIO, directory: str, name: str, mode: int
    ) -> None:
        self.owner, self.name, self.mode = owner, name, mode
        self.path = os.path.join(directory, name)

    def __fspath__(self) -> str:
        return self.path

    def is_symlink(self) -> bool:
        return stat_mode.S_ISLNK(self.mode)

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        return metadata(
            self.owner.call(
                FileIOAction.STAT if follow_symlinks else FileIOAction.LSTAT, self.path
            )
        )

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return stat_mode.S_ISDIR(
            self.stat().st_mode if follow_symlinks and self.is_symlink() else self.mode
        )

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return stat_mode.S_ISREG(
            self.stat().st_mode if follow_symlinks and self.is_symlink() else self.mode
        )


class RemoteEntries:
    def __init__(self, entries: list[RemoteEntry]) -> None:
        self.entries = iter(entries)

    def __iter__(self):
        return self

    def __next__(self) -> RemoteEntry:
        return next(self.entries)

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def metadata(value: JsonValue) -> os.stat_result:
    if not isinstance(value, dict) or not isinstance(value.get("values"), list):
        raise RuntimeError("Host stat returned invalid metadata")
    values = value["values"]
    if not isinstance(values, list) or not all(
        isinstance(item, (int, float)) for item in values
    ):
        raise RuntimeError("Host stat returned invalid numeric metadata")
    attributes = value.get("attributes")
    if not isinstance(attributes, dict) or not all(
        isinstance(item, (int, float)) for item in attributes.values()
    ):
        raise RuntimeError("Host stat returned invalid attribute metadata")
    return os.stat_result(
        [item for item in values if isinstance(item, (int, float))],
        # Named sequence fields are already supplied positionally. The three
        # floating-point timestamps are separate attributes, so retain them
        # along with nanoseconds and the platform's other extra fields.
        {
            name: item
            for name, item in attributes.items()
            if name not in os.stat_result.__match_args__
        },
    )


# These read modules through the C module behind `io`, and its `open_code` opens
# a file through its `open` once a check here has passed. Neither is a new
# request of the Agent, so both stay native.
_NATIVE_IO_CALLERS = (
    "<frozen importlib",
    "<frozen zipimport",
    os.path.dirname(__file__) + os.sep,
)


def _checked_file_type(public: Callable[..., io.RawIOBase]) -> type[_io.FileIO]:
    """The class code finds as `FileIO`, which opens its file as `public` does.

    Calling it returns what `public` returns; a file opened by its native class
    is an instance of it, and a subclass opens its file through `os.open`.
    """

    native = _io.FileIO

    class FileType(type(native)):
        def __call__(cls, *args, **kwargs):
            if cls is not FileIO:
                return super().__call__(*args, **kwargs)
            caller = sys._getframe(1).f_code.co_filename
            chosen = native if caller.startswith(_NATIVE_IO_CALLERS) else public
            return chosen(*args, **kwargs)

        def __instancecheck__(cls, instance):
            return super().__instancecheck__(instance) or (
                cls is FileIO and isinstance(instance, (native, RemoteFile))
            )

        def __subclasscheck__(cls, subclass):
            return super().__subclasscheck__(subclass) or (
                cls is FileIO and issubclass(subclass, (native, RemoteFile))
            )

    def open_descriptor(path: str, flags: int) -> int:
        descriptor = os.open(path, flags, 0o666)
        if descriptor < 0:
            # The Host opened it for an approved path outside the profile.
            os.close(descriptor)
            raise PermissionError(
                f"a FileIO subclass opens only paths this code may use itself: {path!r}"
            )
        return descriptor

    class FileIO(native, metaclass=FileType):
        def __init__(self, file, mode="r", closefd=True, opener=None):
            super().__init__(file, mode, closefd, opener or open_descriptor)

    return FileIO


def _check_the_c_module_of_io() -> None:
    """Give the C module behind `io` the functions `io` has now."""

    def checked(name: str):
        native, public = _io.__dict__[name], io.__dict__[name]

        def call(*args, **kwargs):
            caller = sys._getframe(1).f_code.co_filename
            chosen = native if caller.startswith(_NATIVE_IO_CALLERS) else public
            return chosen(*args, **kwargs)

        return call

    _io.__dict__["FileIO"] = io.__dict__["FileIO"]
    for name in ("open", "open_code"):
        _io.__dict__[name] = checked(name)


def install_python_file_io(ctx: SandboxProcessContext, check: ProfileCheck) -> None:
    owner = PythonFileIO(ctx, check)
    native_realpath = os.path.realpath

    def realpath(path, *, strict=False):
        # Canonicalization probes ancestors as it resolves a final path. Those
        # probes are part of matching, not separate file access requests.
        suppressed = ctx._write_capture_suppressed
        ctx._write_capture_suppressed = True
        try:
            return native_realpath(path, strict=strict)
        finally:
            ctx._write_capture_suppressed = suppressed

    os.path.__dict__["realpath"] = realpath
    native_open = builtins.open
    native_os_open = os.open
    native_read, native_write, native_close = os.read, os.write, os.close
    native_seek, native_fstat, native_truncate = os.lseek, os.fstat, os.ftruncate

    def open_file(
        file,
        mode="r",
        buffering=-1,
        encoding=None,
        errors=None,
        newline=None,
        closefd=True,
        opener=None,
    ):
        remote = owner.files.get(file) if isinstance(file, int) else None
        write = any(letter in mode for letter in "wax+")
        if remote is None and (isinstance(file, int) or not owner.remote(file, write)):
            return native_open(
                file, mode, buffering, encoding, errors, newline, closefd, opener
            )
        if not isinstance(file, int) and not closefd:
            raise ValueError("Cannot use closefd=False with a file name")
        if opener is not None:
            raise ValueError("A custom opener requires a native in-profile path")
        if remote is None:
            if (
                sum(letter in mode for letter in "rwax") != 1
                or set(mode) - set("rwaxbt+")
                or ("b" in mode and "t" in mode)
            ):
                raise ValueError(f"Invalid mode: {mode!r}")
            flags = os.O_RDWR if "+" in mode else os.O_WRONLY if write else os.O_RDONLY
            if "w" in mode:
                flags |= os.O_CREAT | os.O_TRUNC
            if "a" in mode:
                flags |= os.O_CREAT | os.O_APPEND
            if "x" in mode:
                flags |= os.O_CREAT | os.O_EXCL
            remote = owner.open_descriptor(owner.absolute(file), flags, 0o666)
        if buffering == 0:
            if "b" not in mode:
                raise ValueError("Unbuffered text I/O is not supported")
            return remote
        size = io.DEFAULT_BUFFER_SIZE if buffering < 1 else buffering
        buffered = (
            io.BufferedRandom(remote, size)
            if remote.readable() and remote.writable()
            else io.BufferedWriter(remote, size)
            if remote.writable()
            else io.BufferedReader(remote, size)
        )
        return (
            buffered
            if "b" in mode
            else io.TextIOWrapper(
                buffered, encoding, errors, newline, line_buffering=buffering == 1
            )
        )

    def os_open(path, flags, mode=0o777, *, dir_fd=None):
        write = bool(
            flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        if dir_fd is None and owner.remote(path, write):
            return owner.open_descriptor(owner.absolute(path), flags, mode).descriptor
        return native_os_open(path, flags, mode, dir_fd=dir_fd)

    def read(fd, count):
        remote = owner.files.get(fd)
        if remote is None:
            return native_read(fd, count)
        if count < 0:
            raise ValueError("negative read length")
        buffer = bytearray(min(count, 1_048_576))
        length = remote.readinto(buffer)
        return bytes(memoryview(buffer)[:length])

    def write(fd, data):
        remote = owner.files.get(fd)
        return native_write(fd, data) if remote is None else remote.write(data)

    def close(fd):
        remote = owner.files.get(fd)
        return native_close(fd) if remote is None else remote.close()

    def seek(fd, offset, whence):
        remote = owner.files.get(fd)
        return (
            native_seek(fd, offset, whence)
            if remote is None
            else remote.seek(offset, whence)
        )

    def fstat(fd):
        remote = owner.files.get(fd)
        if remote is None:
            return native_fstat(fd)
        value = owner.call(FileIOAction.STAT, remote.name, descriptor=-fd)
        return metadata(value)

    def truncate(fd, length):
        remote = owner.files.get(fd)
        return (
            native_truncate(fd, length) if remote is None else remote.truncate(length)
        )

    native_rmtree = shutil.rmtree
    native_fileio = io.FileIO
    native_stat = os.stat
    native_lstat = os.lstat
    native_readlink, native_symlink = os.readlink, os.symlink
    native_listdir = os.listdir
    native_scandir = os.scandir
    native_unlink = os.unlink
    native_mkdir, native_rmdir = os.mkdir, os.rmdir
    native_rename, native_replace = os.rename, os.replace
    native_fchmod = os.fchmod
    native_chflags = getattr(os, "chflags", None)
    native_path_truncate, native_chmod, native_utime = os.truncate, os.chmod, os.utime

    def fileio(file, mode="r", closefd=True, opener=None):
        write = any(letter in mode for letter in "wax+")
        if isinstance(file, int) and file in owner.files:
            return owner.files[file]
        if not isinstance(file, int) and owner.remote(file, write):
            return open_file(
                file,
                mode if "b" in mode else mode + "b",
                0,
                closefd=closefd,
                opener=opener,
            )
        return native_fileio(file, mode, closefd=closefd, opener=opener)

    def stat(path, *, dir_fd=None, follow_symlinks=True):
        owner.refuse_relative("os.stat", dir_fd)
        if isinstance(path, int):
            return fstat(path)
        if dir_fd is None and owner.remote(path, False):
            value = owner.call(
                FileIOAction.STAT if follow_symlinks else FileIOAction.LSTAT,
                owner.absolute(path),
            )
            return metadata(value)
        return native_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def scandir(path="."):
        if not isinstance(path, int) and owner.remote(path, False):
            directory = owner.absolute(path)
            value = owner.call(FileIOAction.SCANDIR, directory)
            if not isinstance(value, list):
                raise RuntimeError("Host directory listing returned invalid entries")
            entries = []
            for item in value:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("name"), str)
                    or not isinstance(item.get("mode"), int)
                ):
                    raise RuntimeError("Host directory listing returned invalid entry")
                name, mode = item["name"], item["mode"]
                if not isinstance(name, str) or not isinstance(mode, int):
                    raise RuntimeError(
                        "Host directory listing returned invalid entry fields"
                    )
                entries.append(RemoteEntry(owner, directory, name, mode))
            return RemoteEntries(entries)
        return native_scandir(path)

    def lstat(path, *, dir_fd=None):
        owner.refuse_relative("os.lstat", dir_fd)
        if dir_fd is None and owner.remote(path, False):
            return metadata(owner.call(FileIOAction.LSTAT, owner.absolute(path)))
        return native_lstat(path, dir_fd=dir_fd)

    def readlink(path, *, dir_fd=None):
        owner.refuse_relative("os.readlink", dir_fd)
        if dir_fd is None and owner.remote(path, False):
            value = owner.call(FileIOAction.READLINK, owner.absolute(path))
            if not isinstance(value, str):
                raise RuntimeError("Host link read returned invalid text")
            return os.fsencode(value) if isinstance(path, bytes) else value
        return native_readlink(path, dir_fd=dir_fd)

    def symlink(source, destination, target_is_directory=False, *, dir_fd=None):
        owner.refuse_relative("os.symlink", dir_fd)
        if dir_fd is None and owner.remote(destination, True):
            owner.call(
                FileIOAction.SYMLINK,
                owner.absolute(destination),
                content=os.fsdecode(source),
            )
            return None
        return native_symlink(
            source, destination, target_is_directory=target_is_directory, dir_fd=dir_fd
        )

    def listdir(path="."):
        if not isinstance(path, int) and owner.remote(path, False):
            with scandir(path) as entries:
                return [entry.name for entry in entries]
        return native_listdir(path)

    def unlink(path, *, dir_fd=None):
        if dir_fd is None and owner.remote(path, True):
            path = owner.absolute(path)
            ticket, before = owner.prepare_mutation(path)
            try:
                owner.call(FileIOAction.UNLINK, path, descriptor=ticket)
                owner.record_mutation(FILE_WRITE_OP_UNLINK, path, ticket, before)
            finally:
                owner.call(FileIOAction.CLOSE, path, descriptor=ticket)
            return None
        return native_unlink(path, dir_fd=dir_fd)

    def mkdir(path, mode=0o777, *, dir_fd=None):
        owner.refuse_relative("os.mkdir", dir_fd)
        if dir_fd is None and owner.remote(path, True):
            owner.call(FileIOAction.MKDIR, owner.absolute(path), mode=mode)
            return None
        return native_mkdir(path, mode, dir_fd=dir_fd)

    def rmdir(path, *, dir_fd=None):
        if dir_fd is None and owner.remote(path, True):
            owner.call(FileIOAction.RMDIR, owner.absolute(path))
            return None
        return native_rmdir(path, dir_fd=dir_fd)

    def rename_remote(source, destination):
        source, destination = owner.absolute(source), owner.absolute(destination)
        source_ticket, source_before = owner.prepare_mutation(source)
        try:
            target_ticket, target_before = owner.prepare_mutation(destination)
            try:
                owner.call(
                    FileIOAction.RENAME,
                    source,
                    descriptor=source_ticket,
                    destination=destination,
                    destination_descriptor=target_ticket,
                )
                owner.record_mutation(
                    FILE_WRITE_OP_RENAME,
                    source,
                    source_ticket,
                    source_before,
                )
                owner.record_mutation(
                    FILE_WRITE_OP_RENAME,
                    destination,
                    target_ticket,
                    target_before,
                )
            finally:
                owner.call(FileIOAction.CLOSE, destination, descriptor=target_ticket)
        finally:
            owner.call(FileIOAction.CLOSE, source, descriptor=source_ticket)

    def rename(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
        if (
            src_dir_fd is None
            and dst_dir_fd is None
            and (owner.remote(source, True) or owner.remote(destination, True))
        ):
            return rename_remote(source, destination)
        return native_rename(
            source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd
        )

    def replace(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
        if (
            src_dir_fd is None
            and dst_dir_fd is None
            and (owner.remote(source, True) or owner.remote(destination, True))
        ):
            return rename_remote(source, destination)
        return native_replace(
            source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd
        )

    def path_truncate(path, length):
        if isinstance(path, int) and path in owner.files:
            return truncate(path, length)
        if not isinstance(path, int) and owner.remote(path, True):
            remote = owner.open_descriptor(owner.absolute(path), os.O_WRONLY, 0o666)
            try:
                remote.truncate(length)
            finally:
                remote.close()
            return None
        return native_path_truncate(path, length)

    def chmod(path, mode, *, dir_fd=None, follow_symlinks=True):
        owner.refuse_relative("os.chmod", dir_fd)
        owner.refuse_directory_descriptor("os.chmod", path)
        if (
            not isinstance(path, int)
            and dir_fd is None
            and follow_symlinks
            and owner.remote(path, True)
        ):
            owner.call(FileIOAction.CHMOD, owner.absolute(path), mode=mode)
            return None
        return native_chmod(path, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def fchmod(fd, mode):
        owner.refuse_directory_descriptor("os.fchmod", fd)
        return native_fchmod(fd, mode)

    def chflags(path, flags, *, follow_symlinks=True):
        if follow_symlinks and owner.remote(path, True):
            owner.call(FileIOAction.CHFLAGS, owner.absolute(path), mode=flags)
            return None
        if not callable(native_chflags):
            raise NotImplementedError("File flags are unavailable on this platform")
        return native_chflags(path, flags, follow_symlinks=follow_symlinks)

    if callable(native_chflags):
        os.__dict__["chflags"] = chflags

    def utime(path, times=None, *, ns=None, dir_fd=None, follow_symlinks=True):
        owner.refuse_relative("os.utime", dir_fd)
        owner.refuse_directory_descriptor("os.utime", path)
        if (
            not isinstance(path, int)
            and dir_fd is None
            and follow_symlinks
            and owner.remote(path, True)
        ):
            owner.call(FileIOAction.UTIME, owner.absolute(path), times=times, ns=ns)
            return None
        if ns is not None:
            return native_utime(
                path, ns=ns, dir_fd=dir_fd, follow_symlinks=follow_symlinks
            )
        return native_utime(path, times, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def rmtree(path, ignore_errors=False, onerror=None, *, onexc=None, dir_fd=None):
        if dir_fd is not None or not owner.remote(path, True):
            return native_rmtree(
                path,
                ignore_errors=ignore_errors,
                onerror=onerror,
                onexc=onexc,
                dir_fd=dir_fd,
            )
        path = owner.absolute(path)
        ticket, before = owner.prepare_mutation(path)

        def failed(function, target, error):
            if ignore_errors:
                return
            if onexc is not None:
                onexc(function, target, error)
            elif onerror is not None:
                onerror(function, target, (type(error), error, error.__traceback__))
            else:
                raise error

        def remove_tree(directory):
            try:
                value = owner.call(FileIOAction.SCANDIR, directory)
                if not isinstance(value, list):
                    raise RuntimeError(
                        "Host directory listing returned invalid entries"
                    )
            except OSError as error:
                failed(os.scandir, directory, error)
                return
            for entry in value:
                if not isinstance(entry, dict):
                    raise RuntimeError("Host directory listing returned invalid entry")
                name, mode = entry.get("name"), entry.get("mode")
                if not isinstance(name, str) or not isinstance(mode, int):
                    raise RuntimeError("Host directory listing returned invalid fields")
                child = os.path.join(directory, name)
                if stat_mode.S_ISDIR(mode):
                    remove_tree(child)
                else:
                    try:
                        owner.call(FileIOAction.UNLINK, child)
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        failed(os.unlink, child, error)
            try:
                owner.call(
                    FileIOAction.RMDIR,
                    directory,
                    descriptor=ticket if directory == path else None,
                )
            except OSError as error:
                failed(os.rmdir, directory, error)

        try:
            info = metadata(owner.call(FileIOAction.LSTAT, path, descriptor=ticket))
            if stat_mode.S_ISLNK(info.st_mode):
                raise OSError("Cannot call rmtree on a symbolic link")
            remove_tree(path)
            owner.record_mutation(FILE_WRITE_OP_RMTREE, path, ticket, before)
        finally:
            owner.call(FileIOAction.CLOSE, path, descriptor=ticket)

    shutil.__dict__["rmtree"] = rmtree
    io.__dict__["FileIO"] = _checked_file_type(fileio)
    os.__dict__.update(
        stat=stat,
        lstat=lstat,
        readlink=readlink,
        symlink=symlink,
        listdir=listdir,
        scandir=scandir,
        unlink=unlink,
        remove=unlink,
        mkdir=mkdir,
        rmdir=rmdir,
        rename=rename,
        replace=replace,
        truncate=path_truncate,
        chmod=chmod,
        fchmod=fchmod,
        utime=utime,
    )
    builtins.__dict__["open"] = open_file
    io.__dict__["open"] = open_file
    os.__dict__.update(
        open=os_open,
        read=read,
        write=write,
        close=close,
        lseek=seek,
        fstat=fstat,
        ftruncate=truncate,
    )
    _check_the_c_module_of_io()
