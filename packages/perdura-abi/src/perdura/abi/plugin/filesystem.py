"""Plugin-owned filesystem-plane declarations and host copy helpers."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, field_validator


class ArtifactCopyScope(StrEnum):
    """Lifecycle scope for one plugin-owned artifact copy."""

    CONTEXT = "context"
    RUN = "run"


class PluginFilesystemPlaneSpec(BaseModel):
    """Pinned-package-relative copy into an owner-relative runtime target."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: ArtifactCopyScope
    package_relative_source: str
    plugin_relative_target: str

    @field_validator("package_relative_source", "plugin_relative_target")
    def _validate_relative_dir(value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Plugin filesystem directories must be non-empty")
        target_path = Path(normalized)
        if target_path.is_absolute():
            raise ValueError(
                f"Plugin filesystem directories must be relative; value={normalized!r}"
            )
        if any(part in {"", ".", ".."} for part in target_path.parts):
            raise ValueError(
                "Plugin filesystem directories must not contain empty, '.', or "
                f"'..' segments; value={normalized!r}"
            )
        return target_path.as_posix()


class ArtifactCopyDisposition(StrEnum):
    """Outcome of one artifact-copy application."""

    COPIED = "copied"
    SKIPPED = "skipped"
    BACKFILLED = "backfilled"


class ArtifactCopyResult(BaseModel):
    """Structured result for one artifact-copy application."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: str
    scope: ArtifactCopyScope
    plugin_relative_target: str
    disposition: ArtifactCopyDisposition
    copied_file_count: int = 0
    copied_directory_count: int = 0


__all__ = [
    "ArtifactCopyDisposition",
    "ArtifactCopyResult",
    "ArtifactCopyScope",
    "PluginFilesystemPlaneSpec",
]
