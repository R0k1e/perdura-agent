"""Structured file-tool argument models."""

from dataclasses import dataclass
from typing import Any


def _require_path(args: dict[str, Any]) -> str:
    path = str(args.get("path", ""))
    if not path:
        raise ValueError(f"file op requires a non-empty 'path', got args={args!r}")
    return path


@dataclass(frozen=True)
class FileShowArgs:
    path: str
    page: int = 1
    mime: str = ""
    # Text-source paging. Meaningless for media and ignored there, the same
    # "argument does not apply to this source kind" tolerance `page` already
    # has for non-PDF sources.
    offset: int = 0
    limit: int | None = None

    @classmethod
    def from_dict(cls, args: dict[str, Any]) -> "FileShowArgs":
        raw_limit = args.get("limit")
        return cls(
            path=_require_path(args),
            page=int(args.get("page") or 1),
            mime=str(args.get("mime") or ""),
            offset=int(args.get("offset") or 0),
            limit=int(raw_limit) if raw_limit is not None else None,
        )
