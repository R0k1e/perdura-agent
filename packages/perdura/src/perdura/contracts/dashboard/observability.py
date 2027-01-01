"""Immutable Dashboard observability response contracts."""

from __future__ import annotations

from perdura.abi.observability import (
    InstanceUsageReportView,
    ResourceReportView,
    SpanRecord,
    TraceSummary,
)
from pydantic import ConfigDict, RootModel


class DashboardTraceSummaryListResponse(RootModel[tuple[TraceSummary, ...]]):
    """Recent traces, newest first."""

    model_config = ConfigDict(frozen=True)


class DashboardTraceSpanListResponse(RootModel[tuple[SpanRecord, ...]]):
    """All spans of one trace, ordered by start time."""

    model_config = ConfigDict(frozen=True)


class DashboardInstanceUsageView(RootModel[InstanceUsageReportView]):
    """Instance usage with its per-workspace breakdown."""

    model_config = ConfigDict(frozen=True)


class DashboardResourceReportView(RootModel[ResourceReportView]):
    """First value, last value and slope of each sampled quantity."""

    model_config = ConfigDict(frozen=True)
