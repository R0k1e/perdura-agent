"""Bring the work an Agent did in a released build into its context sections, once.

A released build ran an Agent's code in Steps; the upgrade keeps each as a
CodeRun with its archive, which no inference reads. Before its first
inference one Command reads them here and writes what the Agent did since its
last Maintenance into the tail, as a CodeRun would have left it, and an
earlier compressed summary into the work history. The snapshot records how
far it read, so nothing is written twice and nothing reads the archive for a
prompt again.

Entries are only added, each at its own time. An Agent that already worked
natively keeps what it wrote or edited there, in its own order.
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
