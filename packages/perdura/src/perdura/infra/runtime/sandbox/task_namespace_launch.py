"""Host-side argv rendering for the installed namespace constructor."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

from perdura.infra.process.descriptor_tokens import descriptor_token
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    ABSENT_DESCRIPTOR,
    ARGV_SEPARATOR,
    CONSTRUCTOR_PATH,
    JOIN_COMMAND,
    ORDINARY_UID,
    NamespaceCredential,
)

SHARED_MEMORY_DIRECTORY = os.path.join(os.sep, "dev", "shm")


def descriptor_argument(descriptor: int) -> str:
    """Name a descriptor for the launcher, or state that there is none."""
    if descriptor == ABSENT_DESCRIPTOR:
        return str(ABSENT_DESCRIPTOR)
    return descriptor_token(descriptor)


def join_command(
    *,
    user_namespace_fd: int,
    mount_namespace_fd: int,
    network_namespace_fd: int,
    credential: NamespaceCredential,
    argv: Sequence[str],
) -> tuple[str, ...]:
    """Render the one command that enters a Task's namespaces and execs ``argv``.

    The sole authority for that argv shape: every namespace owner renders its
    entry here rather than composing the descriptor order itself.

    A present descriptor is named by token rather than by number, because the
    process that finally launches this command holds it under its own numbering.
    An absent one stays the literal sentinel: it names no descriptor, so there is
    nothing to renumber.
    """

    return (
        CONSTRUCTOR_PATH,
        JOIN_COMMAND,
        descriptor_argument(user_namespace_fd),
        descriptor_argument(mount_namespace_fd),
        descriptor_argument(network_namespace_fd),
        ARGV_SEPARATOR,
        credential.value,
        *argv,
    )


def prepare_ordinary_peer_ipc(path: Path) -> None:
    """Admit the root Linux Host's established ordinary peer to its IPC."""
    if sys.platform == "linux" and os.geteuid() == 0:
        os.chown(path, -1, ORDINARY_UID)
        path.chmod(0o660)
