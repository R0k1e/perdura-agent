from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack
from itertools import islice
from pathlib import Path
from typing import Protocol

from perdura.abi.temporal import render_iso_timestamp
from perdura.app.file_use_cases import (
    BackendFileAccess,
    BackendFileReadFailure,
    BackendFileReadFailureKind,
    FileSearchPage,
)
from perdura.contracts.public.filesystem.browse import (
    BackendDirectoryEntry,
    BackendDirectoryLevel,
)
from perdura.contracts.public.filesystem.tree import FileTreeNode, NodeKind
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.primitive.directory_descriptor import open_directory
from returns.result import Failure, Result, Success


def _level_nodes(directory_fd: int, path_prefix: str) -> list[FileTreeNode]:
    directory_nodes: list[FileTreeNode] = []
    file_nodes: list[FileTreeNode] = []
    with os.scandir(directory_fd) as entries:
        ordered = sorted(entries, key=lambda item: (item.name.casefold(), item.name))
    for entry in ordered:
        node_path = f"{path_prefix}/{entry.name}" if path_prefix else entry.name
        try:
            metadata = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode):
            continue
        if stat.S_ISDIR(metadata.st_mode):
            directory_nodes.append(
                FileTreeNode(name=entry.name, path=node_path, kind=NodeKind.DIR)
            )
            continue
        if not stat.S_ISREG(metadata.st_mode):
            continue
        file_nodes.append(
            FileTreeNode(
                name=entry.name,
                path=node_path,
                kind=NodeKind.FILE,
                size=metadata.st_size,
                modified_at=render_iso_timestamp(
                    metadata.st_mtime,
                    timezone_name="UTC",
                ),
            )
        )
    return [*directory_nodes, *file_nodes]


def _list_level(
    root: Path,
    relative_dir: str,
    *,
    path_prefix: str,
) -> Result[list[FileTreeNode], BackendFileReadFailure]:
    requested = Path(relative_dir)
    if requested.is_absolute() or ".." in requested.parts:
        return Failure(
            BackendFileReadFailure(
                kind=BackendFileReadFailureKind.NOT_FOUND,
                message=f"Invalid relative directory: {relative_dir!r}",
            )
        )
    try:
        with ExitStack() as descriptors:
            directory_fd = open_directory(root, requested.parts, descriptors)
            return Success(_level_nodes(directory_fd, path_prefix))
    except PermissionError:
        return Failure(
            BackendFileReadFailure(
                kind=BackendFileReadFailureKind.FORBIDDEN,
                message=f"Directory access denied: {relative_dir!r}",
            )
        )
    except OSError as error:
        return Failure(
            BackendFileReadFailure(
                kind=(
                    BackendFileReadFailureKind.NOT_DIRECTORY
                    if error.errno == errno.ENOTDIR
                    else BackendFileReadFailureKind.NOT_FOUND
                ),
                message=f"Directory not found: {relative_dir!r}",
            )
        )


def _read_confined_file(
    root: Path,
    relative_path: str,
    *,
    max_bytes: int,
) -> Result[bytes, BackendFileReadFailure]:
    requested = Path(relative_path)
    if requested.is_absolute() or ".." in requested.parts or not requested.parts:
        return Failure(
            BackendFileReadFailure(
                kind=BackendFileReadFailureKind.NOT_FOUND,
                message=(
                    "backend_files.py:_read_confined_file: path escapes the "
                    f"confined root boundary; requested={str(relative_path)!r} "
                    f"boundary={str(root)!r}"
                ),
            )
        )
    try:
        with ExitStack() as descriptors:
            directory_fd = open_directory(root, requested.parts[:-1], descriptors)
            file_fd = os.open(
                requested.parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
            descriptors.callback(os.close, file_fd)
            metadata = os.fstat(file_fd)
            if not stat.S_ISREG(metadata.st_mode):
                return Failure(
                    BackendFileReadFailure(
                        kind=BackendFileReadFailureKind.NOT_FOUND,
                        message=f"Expected a regular file: {relative_path!r}",
                    )
                )
            if metadata.st_size > max_bytes:
                content = b""
                size = metadata.st_size
            else:
                chunks: list[bytes] = []
                remaining = max_bytes + 1
                while remaining:
                    chunk = os.read(file_fd, min(remaining, 65536))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                content = b"".join(chunks)
                size = len(content)
            if size <= max_bytes:
                return Success(content)
    except OSError as error:
        kind = (
            BackendFileReadFailureKind.FORBIDDEN
            if error.errno in {errno.EACCES, errno.EPERM}
            else BackendFileReadFailureKind.NOT_FOUND
        )
        return Failure(
            BackendFileReadFailure(
                kind=kind,
                message=f"File cannot be opened safely: {relative_path!r}",
            )
        )
    return Failure(
        BackendFileReadFailure(
            kind=BackendFileReadFailureKind.TOO_LARGE,
            message=f"File too large: {size} bytes (limit {max_bytes})",
        )
    )


class LocalFileOpener(Protocol):
    def open(self, path: Path, *, reveal: bool) -> None: ...


_DOCUMENT_SUFFIXES = frozenset(
    {
        ".md",
        ".txt",
        ".pdf",
        ".doc",
        ".docx",
        ".odt",
        ".rtf",
        ".xls",
        ".xlsx",
        ".ods",
        ".ppt",
        ".pptx",
        ".odp",
        ".csv",
        ".tsv",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".svg",
    }
)
_EXECUTABLE_HEADERS = (
    b"#!",
    b"\x7fELF",
    b"MZ",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)


class LocalBackendFileAccess(BackendFileAccess):
    def __init__(
        self, *, instance_dir: Path, opener: LocalFileOpener | None = None
    ) -> None:
        # No Perdura Instance folder, this one or another, is offered as a folder
        # to work in.
        self._instance_dir = instance_dir.resolve()
        self._opener = opener

    def open_local_file(self, path: Path) -> Result[None, BackendFileReadFailure]:
        try:
            resolved = path.resolve(strict=True)
            metadata = resolved.stat()
            reveal = True
            if (
                stat.S_ISREG(metadata.st_mode)
                and resolved.suffix.lower() in _DOCUMENT_SUFFIXES
                and not metadata.st_mode & 0o111
            ):
                with resolved.open("rb") as source:
                    header = source.read(4)
                reveal = header.startswith(_EXECUTABLE_HEADERS)
            if self._opener is None:
                raise RuntimeError("Local file opener is not bound")
            self._opener.open(resolved, reveal=reveal)
            return Success(None)
        except FileNotFoundError:
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.NOT_FOUND,
                    message="This file does not exist.",
                )
            )
        except OSError:
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.FORBIDDEN,
                    message="This file could not be opened.",
                )
            )

    """Filesystem adapter for backend host browsing and confined per-root reads.

    Tree listing is lazy: every call returns exactly one directory level.
    """

    def _is_instance_folder(self, folder: Path) -> bool:
        """This Host's Instance, or any folder holding an Instance's MessageLog.

        Every Instance writes its canonical MessageLog when it is first opened,
        so the file recognises an Instance whatever its folder is named.
        """

        return (
            folder.resolve() == self._instance_dir
            or instance_message_log_path(folder).is_file()
        )

    def list_backend_directories(
        self,
        path: Path | None,
    ) -> Result[BackendDirectoryLevel, BackendFileReadFailure]:
        requested = Path.home() if path is None else path
        if not requested.is_absolute():
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.INVALID_PATH,
                    message=(
                        "backend_files.py:list_backend_directories: expected an "
                        f"absolute backend path; path={str(requested)!r}"
                    ),
                )
            )
        try:
            current = requested.resolve(strict=True)
        except FileNotFoundError:
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.NOT_FOUND,
                    message=(
                        "backend_files.py:list_backend_directories: directory "
                        f"does not exist; path={str(requested)!r}"
                    ),
                )
            )
        except PermissionError:
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.FORBIDDEN,
                    message=(
                        "backend_files.py:list_backend_directories: permission "
                        f"denied while resolving directory; path={str(requested)!r}"
                    ),
                )
            )
        if not current.is_dir():
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.NOT_DIRECTORY,
                    message=(
                        "backend_files.py:list_backend_directories: expected a "
                        f"directory; path={str(current)!r}"
                    ),
                )
            )
        try:
            children = tuple(
                BackendDirectoryEntry(name=entry.name, path=entry)
                for entry in sorted(current.iterdir(), key=lambda item: item.name)
                if entry.is_dir() and not self._is_instance_folder(entry)
            )
        except PermissionError:
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.FORBIDDEN,
                    message=(
                        "backend_files.py:list_backend_directories: permission "
                        f"denied while listing directory; path={str(current)!r}"
                    ),
                )
            )
        parent = None if current.parent == current else current.parent
        return Success(
            BackendDirectoryLevel(
                current=current,
                parent=parent,
                directories=children,
            )
        )

    def list_files(
        self,
        root: Path,
        relative_dir: str,
    ) -> Result[list[FileTreeNode], BackendFileReadFailure]:
        normalized_dir = relative_dir.strip("/")
        return _list_level(root, normalized_dir, path_prefix=normalized_dir)

    def search_files(
        self,
        root: Path,
        query: str,
        *,
        limit: int,
        candidate_limit: int,
    ) -> Result[FileSearchPage, BackendFileReadFailure]:
        if not query.strip() or limit < 1 or candidate_limit < 1:
            raise ValueError("File search requires a query and positive limits")
        matches: list[FileTreeNode] = []
        needle = query.casefold()
        examined = 0
        pending: list[tuple[str, ...]] = [()]
        try:
            while pending:
                parts = pending.pop()
                with ExitStack() as descriptors:
                    try:
                        directory_fd = open_directory(root, parts, descriptors)
                    except OSError as error:
                        if parts and error.errno in {
                            errno.ENOENT,
                            errno.ENOTDIR,
                            errno.ELOOP,
                        }:
                            continue
                        raise
                    with os.scandir(directory_fd) as entries:
                        for entry in islice(entries, candidate_limit - examined):
                            examined += 1
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                pending.append((*parts, entry.name))
                                continue
                            relative = "/".join((*parts, entry.name))
                            if (
                                entry.is_file(follow_symlinks=False)
                                and needle in relative.casefold()
                            ):
                                try:
                                    metadata = entry.stat(follow_symlinks=False)
                                except FileNotFoundError:
                                    continue
                                matches.append(
                                    FileTreeNode(
                                        name=entry.name,
                                        path=relative,
                                        kind=NodeKind.FILE,
                                        size=metadata.st_size,
                                        modified_at=render_iso_timestamp(
                                            metadata.st_mtime, timezone_name="UTC"
                                        ),
                                    )
                                )
                                if len(matches) == limit:
                                    return Success(
                                        FileSearchPage(
                                            nodes=tuple(matches),
                                            examined=examined,
                                            incomplete=True,
                                        )
                                    )
                    if examined == candidate_limit:
                        return Success(
                            FileSearchPage(
                                nodes=tuple(matches), examined=examined, incomplete=True
                            )
                        )
        except PermissionError:
            return Failure(
                BackendFileReadFailure(
                    kind=BackendFileReadFailureKind.FORBIDDEN,
                    message="A searched directory is not readable",
                )
            )
        except OSError as error:
            return Failure(
                BackendFileReadFailure(
                    kind=(
                        BackendFileReadFailureKind.NOT_DIRECTORY
                        if error.errno == errno.ENOTDIR
                        else BackendFileReadFailureKind.NOT_FOUND
                    ),
                    message="A searched directory cannot be opened safely",
                )
            )
        return Success(
            FileSearchPage(nodes=tuple(matches), examined=examined, incomplete=False)
        )

    def read_file(
        self,
        root: Path,
        relative_path: str,
        *,
        max_bytes: int,
    ) -> Result[bytes, BackendFileReadFailure]:
        return _read_confined_file(
            root,
            relative_path,
            max_bytes=max_bytes,
        )
