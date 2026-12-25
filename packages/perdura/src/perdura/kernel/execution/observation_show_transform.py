"""Agent-visible projection for one `show(value)` observation."""

from __future__ import annotations

from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    WakeNever,
)
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN

OBSERVATION_SHOWN_VISIBILITY = MessageVisibility(
    inbox=False,
    wake=WakeNever(),
)


__all__ = [
    "OBSERVATION_SHOWN",
    "OBSERVATION_SHOWN_VISIBILITY",
]
