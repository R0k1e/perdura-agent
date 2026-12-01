"""Dashboard results: the latest version of every result, read page by page."""

from __future__ import annotations

from perdura.contracts.dashboard.contexts import DashboardContextResultView
from perdura.primitive.identities import OccurredAt
from pydantic import BaseModel, ConfigDict, Field


class DashboardResultPage(BaseModel):
    """One page of result heads, most recently updated first.

    A result head is the latest version of one deliverable, so a revised result
    sorts by its newest version's commit time. `total_count` counts every head the
    query matches, not only this page, and `unavailable_count` counts Contexts
    that could not be read, so a count is then not a complete total.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    observed_at: OccurredAt
    items: tuple[DashboardContextResultView, ...]
    total_count: int = Field(ge=0)
    unavailable_count: int = Field(ge=0)
    next_cursor: str | None = None
