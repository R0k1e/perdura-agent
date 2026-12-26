"""Filesystem staging and synchronization without format or ownership policy."""

from __future__ import annotations

import errno
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from enum import StrEnum, unique
from pathlib import Path
from threading import Lock
from typing import BinaryIO, Protocol


@unique
class PublicationMode(StrEnum):
    REPLACE = "replace"
    EXCLUSIVE = "exclusive"


class SyncableFile(Protocol):
    def flush(self) -> None: ...

    def fileno(self) -> int: ...


def sync_file(stream: SyncableFile) -> None:
    """Flush and synchronize an owned stream, retaining its inode and lock."""
    stream.flush()
    os.fsync(stream.fileno())


def sync_path(path: Path) -> None:
    """Synchronize a completed file produced by another format owner."""
    with path.open("rb") as stream:
        sync_file(stream)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sync_published_file(path: Path) -> None:
    """Confirm content and its directory entry before acknowledging existing bytes."""
    sync_path(path)
    sync_directory(path.parent)


def sync_published_directory(path: Path) -> None:
    """Confirm an already completed tree's root and published directory entry."""
    sync_directory(path)
    sync_directory(path.parent)


_held_directories: dict[str, int] = {}
_held_directories_lock = Lock()


def _place_names(path: Path) -> frozenset[str]:
    return frozenset({os.path.abspath(path), os.path.realpath(path)})


@contextmanager
def hold_directories(directories: Iterable[Path]) -> Iterator[None]:
    """Keep this process from creating any of `directories` while held.

    Their owner made them. Once one is removed, a directory creation here that
    would bring it back fails with `FileNotFoundError` instead, whichever
    writer asks.
    """
    names = [name for directory in directories for name in _place_names(directory)]
    with _held_directories_lock:
        for name in names:
            _held_directories[name] = _held_directories.get(name, 0) + 1
    try:
        yield
    finally:
        with _held_directories_lock:
            for name in names:
                remaining = _held_directories[name] - 1
                if remaining:
                    _held_directories[name] = remaining
                else:
                    del _held_directories[name]


def _missing_directories(path: Path) -> tuple[Path, ...]:
    """Name the absent directories down to `path`, outermost first."""
    missing: list[Path] = []
    current = path
    while not current.is_dir():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    missing.reverse()
    with _held_directories_lock:
        held = frozenset(_held_directories)
    for directory in missing:
        if _place_names(directory) & held:
            raise FileNotFoundError(
                errno.ENOENT,
                "A held directory is gone and is not recreated",
                str(directory),
            )
    return tuple(missing)


def _create(path: Path, *, mode: int, durable: bool) -> None:
    for directory in _missing_directories(path):
        try:
            directory.mkdir(mode=mode)
        except FileExistsError:
            if not directory.is_dir():
                raise
        if durable:
            sync_directory(directory.parent)


def make_directories(path: Path, *, mode: int = 0o777) -> None:
    """Create `path` and its missing parents, one level at a time.

    A directory held by `hold_directories` -- an Instance root and its fixed
    directories while a Host holds them -- is never created here: a write that
    would recreate one fails instead.
    """
    if path.is_dir():
        return
    _create(path, mode=mode, durable=False)


def ensure_directory(path: Path) -> None:
    """Create directories like `make_directories` and synchronize each new entry."""
    if path.is_dir():
        sync_directory(path)
        if path.parent != path:
            sync_directory(path.parent)
        return
    _create(path, mode=0o777, durable=True)
    sync_directory(path)


def publish_staged(source: Path, target: Path, *, mode: PublicationMode) -> None:
    """Publish completed bytes or a synchronized tree and sync affected parents.

    An exclusive publication links a file; replacement can also move a tree.
    The owner synchronizes the staged content before calling this function.
    """
    if mode is PublicationMode.EXCLUSIVE:
        os.link(source, target)
        source.unlink()
    elif mode is PublicationMode.REPLACE:
        try:
            os.replace(source, target)
        except OSError as failure:
            if failure.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            raise FileExistsError(
                failure.errno, failure.strerror, str(target)
            ) from failure
    else:
        raise ValueError(f"Unsupported publication mode: {mode!r}")
    sync_directory(target.parent)
    if source.parent != target.parent:
        sync_directory(source.parent)


def _remove_failed_staging(
    path: Path,
    failure: BaseException,
    before_mutation: Callable[[], None] | None = None,
) -> None:
    try:
        if before_mutation is not None:
            before_mutation()
        path.unlink(missing_ok=True)
    except Exception as cleanup_error:
        failure.add_note(f"Staging cleanup failed for {path!s}: {cleanup_error}")


@contextmanager
def staged_file(
    target: Path,
    *,
    permissions: int,
    mode: PublicationMode,
    before_mutation: Callable[[], None] | None = None,
) -> Iterator[BinaryIO]:
    """Stream into a private sibling, then publish with exact file permissions."""
    if before_mutation is not None:
        before_mutation()
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w+b") as stream:
            os.fchmod(stream.fileno(), permissions)
            yield stream
            sync_file(stream)
        if before_mutation is not None:
            before_mutation()
        publish_staged(temporary, target, mode=mode)
    except BaseException as failure:
        _remove_failed_staging(temporary, failure, before_mutation)
        raise


def write_bytes(
    target: Path,
    payload: bytes,
    *,
    permissions: int,
    mode: PublicationMode,
    before_mutation: Callable[[], None] | None = None,
) -> None:
    with staged_file(
        target, permissions=permissions, mode=mode, before_mutation=before_mutation
    ) as stream:
        stream.write(payload)


def read_present(path: Path) -> bytes | None:
    """The bytes of ``path``, or ``None`` when it is absent.

    A file that is there and cannot be read raises: a caller that took it for
    absent would write over content that is not lost.
    """

    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def write_new_file(path: Path, payload: bytes, *, permissions: int) -> None:
    """Write one exclusive staged member, applying the ordinary creation umask.

    Its tree owner synchronizes containing directories before publication.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, permissions)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            sync_file(stream)
    except BaseException as failure:
        _remove_failed_staging(path, failure)
        raise


__all__ = [
    "PublicationMode",
    "ensure_directory",
    "hold_directories",
    "make_directories",
    "publish_staged",
    "read_present",
    "staged_file",
    "sync_directory",
    "sync_file",
    "sync_path",
    "sync_published_directory",
    "sync_published_file",
    "write_bytes",
    "write_new_file",
]
