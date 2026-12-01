"""Typed marker that cites one long text body in the Job value store."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.execution.python_value import PythonValueRef
from pydantic import BaseModel, ConfigDict, Field, ValidationError

LONG_TEXT_KEY = "long_text"


class LongTextMarkerBody(BaseModel):
    """The reference, length, and Mailbox display of one spilled string."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ref: PythonValueRef
    total_characters: Annotated[int, Field(ge=1)]
    display: str


class LongTextMarker(BaseModel):
    """One ABI model serialised as a single-key object in place of a long string."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    long_text: LongTextMarkerBody


def parse_long_text_marker(value: object) -> LongTextMarker | None:
    """Return the marker when *value* is exactly that single-key object."""

    if not isinstance(value, dict) or LONG_TEXT_KEY not in value:
        return None
    try:
        return LongTextMarker.model_validate(value)
    except ValidationError:
        return None


__all__ = [
    "LONG_TEXT_KEY",
    "LongTextMarker",
    "LongTextMarkerBody",
    "parse_long_text_marker",
]
