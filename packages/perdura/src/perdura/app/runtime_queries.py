"""Application query boundary for runtime and host dashboard projections."""

from __future__ import annotations

from typing import Protocol

from perdura.app.application_boundary import BoundaryCallContext, BoundaryError
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardModelPriceView,
    DashboardProviderModelsView,
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
)
from returns.result import Result


class RuntimeQueries(Protocol):
    async def dashboard_provider_models(
        self, context: BoundaryCallContext, provider: str, auth_file: str | None = None
    ) -> Result[DashboardProviderModelsView, BoundaryError]: ...

    async def dashboard_model_price(
        self, context: BoundaryCallContext, provider: str, model_name: str
    ) -> Result[DashboardModelPriceView, BoundaryError]: ...

    async def account_usage(self) -> DashboardRuntimeAccountUsageView: ...

    def diagnostics(self) -> DashboardRuntimeDiagnosticsView: ...


__all__ = ["RuntimeQueries"]
