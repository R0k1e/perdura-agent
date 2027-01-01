"""Dashboard response envelopes around canonical diagnostic measurements."""

from perdura.abi.observability import (
    ContextObservabilityView,
    InferenceObservabilityView,
    RuntimeStatsView,
    UsageView,
)
from pydantic import ConfigDict, RootModel


class DashboardSystemDiagnosticsView(RootModel[RuntimeStatsView]):
    model_config = ConfigDict(frozen=True)


class DashboardUsageView(RootModel[UsageView]):
    model_config = ConfigDict(frozen=True)


class DashboardContextObservabilityView(RootModel[ContextObservabilityView]):
    model_config = ConfigDict(frozen=True)


class DashboardInferenceObservabilityView(RootModel[InferenceObservabilityView]):
    model_config = ConfigDict(frozen=True)
