"""Media reference contracts for provider-visible file inputs."""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.plugin.media import MediaPresentationKind
from pydantic import BaseModel, ConfigDict


class MediaDisplayIntent(StrEnum):
    """Agent-requested display intent for a media input."""

    AUTO = "auto"


class MediaInputRef(BaseModel):
    """Immutable reference to a file selected for later media presentation."""

    model_config = ConfigDict(frozen=True)

    path: str
    filename: str
    media_type: str
    sha256: str
    source_path: str
    resource_id: str | None = None
    page: int | None = None
    page_count: int | None = None
    display_intent: MediaDisplayIntent = MediaDisplayIntent.AUTO


class MediaPresentationPlan(BaseModel):
    """Planned provider-independent presentation for one media input."""

    model_config = ConfigDict(frozen=True)

    kind: MediaPresentationKind
    source: MediaInputRef
    paths: tuple[str, ...] = ()
    pages: tuple[int, ...] = ()
    timestamps: tuple[float, ...] = ()
    output_media_type: str = ""
    reason: str = ""


class MediaPlanningContext(BaseModel):
    """Runtime information needed to select a media presentation."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    max_media_items: int | None = None
    # Presentations a provider refused for the source being planned; the
    # planner selects below them.
    refused_presentations: frozenset[MediaPresentationKind] = frozenset()


__all__ = [
    "MediaDisplayIntent",
    "MediaInputRef",
    "MediaPlanningContext",
    "MediaPresentationPlan",
]
