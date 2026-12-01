"""Immutable Dashboard health payloads."""

from __future__ import annotations

from perdura.primitive.health import HealthProfile, HealthStatus
from perdura.primitive.identities import HealthCheckId
from pydantic import BaseModel, ConfigDict


class DashboardHealthCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    profile: HealthProfile = HealthProfile.QUICK


class DashboardHealthItemView(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: HealthCheckId
    title: str
    status: HealthStatus
    message: str
    code: str | None = None
    guide: str = ""
    requires_sudo: bool = False


class DashboardHealthReportView(BaseModel):
    model_config = ConfigDict(frozen=True)

    profile: HealthProfile
    status: HealthStatus
    items: tuple[DashboardHealthItemView, ...]
    measured_at: float | None = None
