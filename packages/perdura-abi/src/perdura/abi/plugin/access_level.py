"""How far an access reaches, for requests, rules and the sandbox alike."""

from __future__ import annotations

from enum import StrEnum


class AccessScope(StrEnum):
    FILE = "FILE"
    PROCESS = "PROCESS"


class PermissionLevel(StrEnum):
    NONE = "none"
    READ = "read"
    READ_WRITE = "read_write"


class FilesystemObjectExtent(StrEnum):
    EXACT = "exact"
    DIRECTORY = "directory"


__all__ = ["AccessScope", "FilesystemObjectExtent", "PermissionLevel"]
