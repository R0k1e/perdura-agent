"""Which version of an external source one operation read.

A source names itself: the canonical path of a file, the URL of a page, or the
id of a Runtime object such as a WorkItem. Its version is whatever the source
itself offers, so a source that offers none is recorded without one.
"""

from __future__ import annotations

from enum import StrEnum, unique

from pydantic import BaseModel, ConfigDict, Field

# The most references one call rests on.
BASED_ON_LIMIT = 64


@unique
class SourceVersionKind(StrEnum):
    """What kind of evidence a source offers for its version."""

    # A revision number or fact the Runtime itself owns.
    REVISION = "revision"
    # An HTTP response's ETag.
    ETAG = "etag"
    # The SHA-256 of a file's bytes.
    DIGEST = "digest"
    # An HTTP response's Last-Modified.
    MODIFIED = "modified"


class SourceVersion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: SourceVersionKind
    value: str = Field(min_length=1)

    def __str__(self) -> str:
        return f"{self.kind.value} {self.value}"


class SourceRead(BaseModel):
    """One source as it was when it was read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str = Field(min_length=1)
    # None for a source that offered no version: it is never compared.
    version: SourceVersion | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def latest_reads(reads: tuple[SourceRead, ...]) -> tuple[SourceRead, ...]:
    """The last read of each source, in the order the sources first appear."""

    latest: dict[str, SourceRead] = {}
    for read in reads:
        latest[read.source] = read
    return tuple(latest.values())


def bounded_reads(reads: tuple[SourceRead, ...], limit: int) -> tuple[SourceRead, ...]:
    """At most ``limit`` reads, where those left out stay visible.

    The earliest are replaced by one read without a version, so whatever rests
    on the whole cannot be taken as checked.
    """

    if len(reads) <= limit:
        return reads
    kept = reads[len(reads) - limit + 1 :]
    return (SourceRead(source=f"{len(reads) - len(kept)} earlier sources"), *kept)


__all__ = [
    "BASED_ON_LIMIT",
    "SourceRead",
    "SourceVersion",
    "SourceVersionKind",
    "bounded_reads",
    "latest_reads",
]
