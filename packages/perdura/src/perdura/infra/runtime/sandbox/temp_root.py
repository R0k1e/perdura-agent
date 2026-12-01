"""Resolved temporary data roots and private short socket addresses."""

from __future__ import annotations

import os
import stat
import tempfile
import uuid
from pathlib import Path

from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts

# `sockaddr_un.sun_path` holds 104 bytes on macOS and 108 on Linux, both
# counting the terminating NUL. The smaller platform is the constraint every
# address has to satisfy, so it is the one stated here.
AF_UNIX_PATH_MAX_BYTES = 103


def sandbox_temp_root(facts: FilesystemFacts) -> str:
    """Return the temporary directory as the operating system kernel names it.

    macOS reaches the temporary directory through symlinks (`/tmp` to
    `/private/tmp`, `/var` to `/private/var`). A confined child must be handed
    an already-resolved path: resolving the symlink requires reading it, and a
    deny-default profile does not authorize that, so an unresolved address is
    refused even when the profile authorizes the resolved target. Resolving at
    the source keeps the address a sandboxed process connects to and the rule
    that admits it in one form.
    """
    return str(facts.resolved(tempfile.gettempdir()))


def ensure_user_temporary_directory() -> str:
    """Acquire the Host user's private directory under canonical system `/tmp`."""
    uid = os.getuid()
    directory = Path(SANDBOX_TEMPORARY_DIRECTORY).resolve() / f"perdura-{uid}"
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    metadata = directory.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != uid
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise PermissionError(
            "location=ensure_user_temporary_directory "
            "cause=the user temporary directory is unsafe "
            f"context=path={str(directory)!r} uid={uid} "
            f"owner={metadata.st_uid} mode={stat.filemode(metadata.st_mode)} "
            "expected=a directory owned by this user with mode 0700"
        )
    return str(directory)


def allocate_sandbox_socket_path(prefix: str) -> Path:
    """Allocate an address independently of temporary data and Instance roots."""
    directory = Path(ensure_user_temporary_directory())
    path = directory / f"{prefix}-{uuid.uuid4().hex}.sock"
    encoded = len(os.fsencode(path))
    if encoded > AF_UNIX_PATH_MAX_BYTES:
        raise ValueError(
            "location=allocate_sandbox_socket_path "
            "cause=socket address exceeds the platform maximum "
            f"context=path={str(path)!r} bytes={encoded} "
            f"directory_bytes={len(os.fsencode(directory))} prefix={prefix!r} "
            f"expected=at most {AF_UNIX_PATH_MAX_BYTES} bytes"
        )
    return path


__all__ = [
    "AF_UNIX_PATH_MAX_BYTES",
    "allocate_sandbox_socket_path",
    "ensure_user_temporary_directory",
    "sandbox_temp_root",
]
