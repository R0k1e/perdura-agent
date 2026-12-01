"""Owner-only atomic file writes shared by host secret backends."""

from __future__ import annotations

import fcntl
import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from perdura.primitive.durable_io import make_directories

_OWNER_ONLY = 0o600
_PRIVATE_DIRECTORY = 0o700


def _private_parent(path: Path) -> None:
    directory = path.parent
    make_directories(directory, mode=_PRIVATE_DIRECTORY)
    directory.chmod(_PRIVATE_DIRECTORY)


@contextmanager
def secret_writer_lock(path: Path) -> Iterator[None]:
    """Serialize the complete transaction across objects and processes."""
    _private_parent(path)
    lock_path = path.with_name(path.name + ".lock")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, _OWNER_ONLY)
    try:
        os.fchmod(descriptor, _OWNER_ONLY)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def write_owner_only_bytes(path: Path, data: bytes) -> None:
    """Publish a complete file whose plaintext is private from creation."""
    _private_parent(path)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(16)}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _OWNER_ONLY
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), _OWNER_ONLY)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_owner_only_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text with owner read/write permissions only."""
    write_owner_only_bytes(path, text.encode("utf-8"))


__all__ = ["secret_writer_lock", "write_owner_only_bytes", "write_owner_only_text"]
