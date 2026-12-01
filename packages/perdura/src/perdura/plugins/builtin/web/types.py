from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class DownloadedFile(BaseModel, frozen=True):
    model_config = ConfigDict(frozen=True)

    path: str
    url: str
    filename: str
    content_type: str
    size_bytes: int
    sha256: str


__all__ = ["DownloadedFile"]
