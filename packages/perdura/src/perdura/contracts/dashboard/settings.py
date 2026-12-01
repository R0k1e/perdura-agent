"""Dashboard settings contracts."""

from __future__ import annotations

from perdura.abi.plugin.provider import ProviderDescriptor
from pydantic import BaseModel, ConfigDict


class ProviderOptionsCatalogView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    protocol_details: tuple[ProviderDescriptor, ...]


__all__ = ["ProviderOptionsCatalogView"]
