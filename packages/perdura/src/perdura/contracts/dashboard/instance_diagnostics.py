"""Immutable Dashboard instance diagnostics payloads."""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    AccountUsageErrorCode,
    AccountUsageWindow,
    ModelListSource,
    ProviderAuthSource,
    ProviderErrorCode,
    ProviderModelPrice,
    ReasoningEffort,
)
from pydantic import BaseModel, ConfigDict


class DashboardRuntimeAccountUsageView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model_name: str | None = None
    provider: str | None = None
    supported: bool = False
    access_mode: AccountUsageAccessMode = AccountUsageAccessMode.NONE
    access_ready: bool = False
    title: str = "Account usage"
    plan: str | None = None
    lines: tuple[str, ...] = ()
    # The same structured windows `render_account_usage_lines` flattens into
    # `lines` -- additive, not a replacement, so a consumer that needs the
    # real `used_percent`/`reset_at` numbers reads them here instead of
    # parsing the prose `lines` back apart.
    windows: tuple[AccountUsageWindow, ...] = ()
    error: str | None = None
    # Why the last read failed, so a Dashboard says it in its own words; the
    # windows above are then the last good read, taken at `fetched_at`.
    error_code: AccountUsageErrorCode | None = None
    fetched_at: float | None = None


class DashboardProviderModelOptionView(BaseModel):
    model_config = ConfigDict(frozen=True, protected_namespaces=())

    model_name: str
    display_name: str = ""
    supported_efforts: tuple[ReasoningEffort, ...] = ()


class DashboardProviderModelsView(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    models: tuple[DashboardProviderModelOptionView, ...] = ()
    source: ModelListSource = ModelListSource.UNAVAILABLE
    error: str | None = None
    # Lets the surface tell a rejected login apart from an unreachable network
    # without parsing ``error``.
    error_code: ProviderErrorCode | None = None
    # Where this provider reads its default login on this machine, when it has
    # one; the path is that source's file when it is a file.
    default_auth_source: ProviderAuthSource | None = None
    default_auth_path: str | None = None


class DashboardModelPriceView(BaseModel):
    """What the bundled price table holds for one model name, if anything."""

    model_config = ConfigDict(frozen=True, protected_namespaces=())

    provider: str
    model_name: str
    price: ProviderModelPrice | None = None


class DashboardSandboxState(StrEnum):
    """How this Host's Tasks run, read from its in-force process boundary."""

    AVAILABLE = "available"
    UNSANDBOXED = "unsandboxed"
    DEGRADED = "degraded"


class DashboardSandboxView(BaseModel):
    """The Host's sandbox state and the command that would enable it, if any."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: DashboardSandboxState = DashboardSandboxState.AVAILABLE
    command: str | None = None
    requires_sudo: bool = False


class DashboardRuntimeDiagnosticsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: tuple[str, ...] = ()
    sandbox: DashboardSandboxView = DashboardSandboxView()
