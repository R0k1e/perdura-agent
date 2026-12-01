"""Application-owned product update boundary models."""

from __future__ import annotations

from perdura.contracts.update_surface import ProductUpdateStatus
from pydantic import BaseModel, ConfigDict


class GuidedUpgradePlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    summary: str
    steps: tuple[str, ...]
    primary_command: str | None
    primary_url: str | None


class ProductUpdateSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    current_product_version: str
    current_backend_version: str | None
    latest_product_version: str | None
    status: ProductUpdateStatus
    detail: str
    guided_upgrade: GuidedUpgradePlan


__all__ = (
    "GuidedUpgradePlan",
    "ProductUpdateSummary",
)
