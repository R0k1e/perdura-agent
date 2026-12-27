"""The fact by which development builds recorded that released Steps were carried.

The upgrade writes the entries of released Steps itself. The name stays readable
for a log that holds the fact.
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
