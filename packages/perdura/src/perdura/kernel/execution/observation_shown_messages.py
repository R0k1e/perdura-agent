"""The one Command that commits a `show(value)` observation fact."""

from __future__ import annotations

from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

SHOW_OBSERVATION = CommandName("observation.show.publish")


class PublishObservationShown(BaseModel):
    """Commit one Python-value show() observation as a canonical Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact: ObservationShownFact
    message_id: MessageId
    occurred_at: OccurredAt


__all__ = [
    "SHOW_OBSERVATION",
    "PublishObservationShown",
]
