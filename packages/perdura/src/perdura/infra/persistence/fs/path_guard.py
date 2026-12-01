"""Filesystem-owned confined path resolution."""

from __future__ import annotations

import mimetypes
from enum import StrEnum
from pathlib import Path, PurePosixPath

from perdura.app.application_boundary import (
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    NotFoundBoundaryError,
)
from perdura.contracts.dashboard.plugins import PluginAssetContent
from returns.result import Failure, Result, Success

mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("application/wasm", ".wasm")


class ConfinedAssetErrorKind(StrEnum):
    BLOCKED = "blocked"
    NOT_FOUND = "not_found"


class ConfinedAssetError(Exception):
    """A requested asset is blocked or cannot be read under its owning root."""

    def __init__(self, kind: ConfinedAssetErrorKind, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


def resolve_confined_asset(root: Path, file_path: str) -> Path:
    """Return one regular file confined to ``root``."""
    if (
        not file_path
        or "\\" in file_path
        or "\x00" in file_path
        or file_path.startswith("/")
    ):
        raise ConfinedAssetError(
            ConfinedAssetErrorKind.NOT_FOUND,
            "Asset not found",
        )
    if ".." in Path(file_path).parts:
        raise ConfinedAssetError(
            ConfinedAssetErrorKind.BLOCKED,
            "Asset path blocked",
        )
    resolved_root = root.resolve()
    try:
        target = (resolved_root / file_path).resolve()
    except (OSError, ValueError):
        raise ConfinedAssetError(
            ConfinedAssetErrorKind.NOT_FOUND,
            "Asset not found",
        ) from None
    if not target.is_relative_to(resolved_root):
        raise ConfinedAssetError(
            ConfinedAssetErrorKind.BLOCKED,
            "Asset path blocked",
        )
    try:
        target_is_file = target.is_file()
    except OSError:
        raise ConfinedAssetError(
            ConfinedAssetErrorKind.NOT_FOUND,
            "Asset not found",
        ) from None
    if not target_is_file:
        raise ConfinedAssetError(
            ConfinedAssetErrorKind.NOT_FOUND,
            "Asset not found",
        )
    return target


def resolve_confined_dashboard_asset(
    root: Path,
    file_path: str,
) -> Result[PluginAssetContent, BoundaryError]:
    """Read only the Plugin's declared UI asset directory."""

    if PurePosixPath(file_path).parts[:1] != ("dashboard",):
        return Failure(
            NotFoundBoundaryError(problem=BoundaryProblem(message="Asset not found"))
        )
    return resolve_confined_plugin_asset(root, file_path)


def resolve_confined_plugin_asset(
    root: Path,
    file_path: str,
) -> Result[PluginAssetContent, BoundaryError]:
    """Adapt filesystem confinement failures to the Application boundary error domain."""

    try:
        path = resolve_confined_asset(root, file_path)
        media_type, _encoding = mimetypes.guess_type(path.name)
        return Success(
            PluginAssetContent(
                content=path.read_bytes(),
                media_type=media_type,
            )
        )
    except ConfinedAssetError as error:
        problem = BoundaryProblem(message=error.detail)
        if error.kind is ConfinedAssetErrorKind.BLOCKED:
            return Failure(ForbiddenBoundaryError(problem=problem))
        return Failure(NotFoundBoundaryError(problem=problem))
    except OSError:
        return Failure(
            NotFoundBoundaryError(problem=BoundaryProblem(message="Asset not found"))
        )


__all__ = [
    "ConfinedAssetError",
    "ConfinedAssetErrorKind",
    "resolve_confined_asset",
    "resolve_confined_dashboard_asset",
    "resolve_confined_plugin_asset",
]
