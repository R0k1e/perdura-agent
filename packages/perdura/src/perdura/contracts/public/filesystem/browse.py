from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict


class BackendDirectoryEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    path: Path


class BackendDirectoryLevel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    current: Path
    parent: Path | None
    directories: tuple[BackendDirectoryEntry, ...]


__all__ = ["BackendDirectoryEntry", "BackendDirectoryLevel"]
