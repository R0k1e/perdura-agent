"""Scope provenance value used by Plugin configuration projections."""

from __future__ import annotations

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.ownership import OwnerScopeKind
from pydantic import BaseModel, ConfigDict, Field


class PluginConfigValueSource(BaseModel):
    """Which scope supplied one value in a resolved configuration.

    A field its editor declared as an inheritance unit merges by identity, so
    the answer is per entry and ``entry_key`` names it under that unit's key.
    Every other field is replaced wholesale by the scope that sets it, so the
    answer is per field and ``entry_key`` is absent.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str = Field(min_length=1)
    entry_key: str | None = Field(default=None, min_length=1)
    owner_kind: OwnerScopeKind
    context_origin: ContextRevision | None = None


__all__ = ["PluginConfigValueSource"]
