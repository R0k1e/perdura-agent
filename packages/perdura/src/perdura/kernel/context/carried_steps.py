"""The fact by which development builds recorded that released Steps were carried.

The upgrade writes the entries of released Steps itself. A log of the current format
that holds the fact does not read without its name.
"""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name
from pydantic import BaseModel, ConfigDict, Field

STEPS_CARRIED = parse_message_name("context.steps_carried")


class StepsCarried(BaseModel):
    """The Steps before ``through`` are in the context sections."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    through: int = Field(ge=1)


__all__ = [
    "STEPS_CARRIED",
    "StepsCarried",
]
