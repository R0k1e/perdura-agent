"""The one reviewed claim a persisted shape is declared with."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class PersistedStructure(BaseModel):
    """One reviewed claim about a partition or Message payload's current shape."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
