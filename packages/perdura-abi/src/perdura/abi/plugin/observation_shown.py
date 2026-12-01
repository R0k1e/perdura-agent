"""Canonical fact carried by one `show(value)` observation.

`show()` on a Python value that is not a file path or raw bytes mints this
fact so the Agent can cite it. The Agent-facing mailbox gist is the one-line
page coordinates; the canonical `text` is the full body.
"""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field

OBSERVATION_SHOWN: MessageName = parse_message_name("observation.show")


class ObservationShownFact(BaseModel):
    """One Python-value observation minted by `show(value)`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId | None = None
    source_name: str | None = None
    text: str = Field(min_length=1)
    offset: int = Field(ge=0)
    limit: int = Field(gt=0)
    total: int = Field(ge=0)
    truncated: bool = False
    next_offset: int | None = None


__all__ = [
    "OBSERVATION_SHOWN",
    "ObservationShownFact",
]
