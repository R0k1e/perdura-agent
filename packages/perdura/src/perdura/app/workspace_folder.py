"""Admit an existing Host folder as a workspace directory."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum, unique
from pathlib import Path, PurePosixPath

from perdura.app.application_boundary import BoundaryProblem, ValidationBoundaryError
from returns.result import Failure, Result, Success


@unique
class WorkspaceFolderRefusal(StrEnum):
    NOT_ABSOLUTE = "not_absolute"
    MISSING = "missing"
    NOT_DIRECTORY = "not_directory"
    SYSTEM = "system"
    INSTANCE = "instance"
    PROTECTED_STORAGE = "protected_storage"
    HOST_CONFIGURATION = "host_configuration"


class WorkspaceFolderRefused(ValueError):
    def __init__(self, reason: WorkspaceFolderRefusal, path: str) -> None:
        self.reason = reason
        self.path = path
        super().__init__(f"This folder cannot be a workspace ({reason.value}): {path}")


_HOST_ROOT = PurePosixPath("/")

# Shared system roots, relative to the Host root: the directory itself is
# refused, a folder below it is not.
SYSTEM_DIRECTORIES = tuple(
    _HOST_ROOT / item
    for item in (
        "",
        "Applications",
        "Users",
        "Volumes",
        "home",
        "media",
        "mnt",
        "opt",
        "private",
        "private/tmp",
        "private/var",
        "root",
        "srv",
        "tmp",
        "var",
        "var/tmp",
    )
)
# Operating-system trees, relative to the Host root: the directory and everything inside it is refused.
SYSTEM_TREES = tuple(
    _HOST_ROOT / item
    for item in (
        "Library",
        "System",
        "bin",
        "boot",
        "cores",
        "dev",
        "etc",
        "lib",
        "lib32",
        "lib64",
        "nix",
        "private/etc",
        "private/var/db",
        "private/var/log",
        "proc",
        "run",
        "sbin",
        "snap",
        "sys",
        "usr",
        "var/db",
        "var/lib",
        "var/log",
    )
)


def _overlaps(candidate: Path, guarded: Path) -> bool:
    return candidate.is_relative_to(guarded) or guarded.is_relative_to(candidate)


@dataclass(frozen=True)
class WorkspaceFolderPolicy:
    """Which Host folders a workspace may use, judged on every spelling."""

    instance_root: Path
    protected_storage_roots: Callable[[], tuple[Path, ...]]
    host_home: Path

    def admit(self, requested: str) -> Path:
        """Return the resolved folder, or raise the refusal that applies."""

        spelling = Path(requested)
        if not spelling.is_absolute():
            raise WorkspaceFolderRefused(WorkspaceFolderRefusal.NOT_ABSOLUTE, requested)
        resolved = Path(os.path.realpath(spelling))
        if not resolved.exists():
            raise WorkspaceFolderRefused(WorkspaceFolderRefusal.MISSING, requested)
        if not resolved.is_dir():
            raise WorkspaceFolderRefused(
                WorkspaceFolderRefusal.NOT_DIRECTORY, requested
            )
        for candidate in dict.fromkeys((Path(os.path.normpath(spelling)), resolved)):
            refusal = self._refusal(candidate)
            if refusal is not None:
                raise WorkspaceFolderRefused(refusal, requested)
        return resolved

    def admit_requested(
        self, requested: str | None
    ) -> Result[str | None, ValidationBoundaryError]:
        """Admit a creation request's optional folder, or name why it is refused."""

        if requested is None:
            return Success(None)
        try:
            return Success(str(self.admit(requested)))
        except WorkspaceFolderRefused as refused:
            return Failure(
                ValidationBoundaryError(
                    problem=BoundaryProblem(
                        message=str(refused),
                        detail={"reason": refused.reason.value},
                    )
                )
            )

    def _refusal(self, candidate: Path) -> WorkspaceFolderRefusal | None:
        posix = PurePosixPath(candidate.as_posix())
        if posix in SYSTEM_DIRECTORIES or any(
            posix.is_relative_to(tree) for tree in SYSTEM_TREES
        ):
            return WorkspaceFolderRefusal.SYSTEM
        instance = Path(os.path.realpath(self.instance_root))
        if _overlaps(candidate, instance) or _overlaps(candidate, self.instance_root):
            return WorkspaceFolderRefusal.INSTANCE
        if any(
            _overlaps(candidate, root) or _overlaps(candidate, root.resolve())
            for root in self.protected_storage_roots()
        ):
            return WorkspaceFolderRefusal.PROTECTED_STORAGE
        if any(
            _holds_host_configuration(candidate, home)
            for home in dict.fromkeys(
                (self.host_home, Path(os.path.realpath(self.host_home)))
            )
        ):
            return WorkspaceFolderRefusal.HOST_CONFIGURATION
        return None


def _holds_host_configuration(candidate: Path, home: Path) -> bool:
    """Whether a folder is or contains the home, or lies in one of its dot directories.

    The home's configuration and login state live in directories whose names
    start with a dot, whatever tool wrote them, and a workspace reads and writes
    its whole tree.
    """

    if home.is_relative_to(candidate):
        return True
    if not candidate.is_relative_to(home):
        return False
    return any(part.startswith(".") for part in candidate.relative_to(home).parts)
