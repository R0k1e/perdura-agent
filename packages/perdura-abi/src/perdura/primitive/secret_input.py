"""A tool contract's declaration of the call arguments that accept a secret."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

WILDCARD_SEGMENT = "*"
_SEPARATOR = "."


class SecretEncoding(StrEnum):
    """How a filled value is written into the text around it."""

    URL_COMPONENT = "url_component"


class SecretInput(BaseModel):
    """One argument position that accepts a secret, and the sink that fills it.

    ``path`` is dot separated keys into the call's arguments. ``*`` matches one
    key or list index. A path covers every position beneath it, so ``headers``
    covers ``headers.Authorization``. The sink names where the filled value
    goes (``SecretResolver`` ``ALLOWED_SECRET_SINKS``).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    sink: str = Field(min_length=1)
    plaintext_is_secret: bool = False
    """Whether a literal typed here is itself a secret, so the call's record and
    result redact it (a bot token). False where the position takes ordinary
    text that may also hold a reference (a URL, a header, a tool argument)."""
    encode: SecretEncoding | None = None
    """How a filled value is written into the text around it. ``url_component``
    percent-encodes it, for a position inside a URL."""
    reference_only: bool = Field(default=False, exclude_if=lambda value: not value)
    """Retain the reference for the future effect that will use this sink."""

    @field_validator("path")
    @classmethod
    def _segments_are_not_empty(cls, value: str) -> str:
        if any(not segment for segment in value.split(_SEPARATOR)):
            raise ValueError("A secret input path has an empty segment")
        return value


def secret_input_covers(pattern: str, path: Sequence[str]) -> bool:
    """Whether a declared pattern covers the position ``path`` names."""

    segments = pattern.split(_SEPARATOR)
    if len(segments) > len(path):
        return False
    return all(
        declared in {WILDCARD_SEGMENT, actual}
        for declared, actual in zip(segments, path, strict=False)
    )


def covering_secret_input(
    inputs: Iterable[SecretInput], path: Sequence[str]
) -> SecretInput | None:
    """The declared input covering ``path``, the most specific one first."""

    covering = [item for item in inputs if secret_input_covers(item.path, path)]
    if not covering:
        return None
    return max(covering, key=lambda item: item.path.count(_SEPARATOR))


__all__ = [
    "WILDCARD_SEGMENT",
    "SecretEncoding",
    "SecretInput",
    "covering_secret_input",
    "secret_input_covers",
]
