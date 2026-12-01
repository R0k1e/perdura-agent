"""Replaceable contributions for the complete Run's measured totals."""

import math
from bisect import bisect_left, insort
from collections import Counter
from dataclasses import dataclass, field

from perdura.abi.observability import (
    ObservedStepTerminalKind,
    StepObservationView,
    ToolStatisticsRowView,
    ToolTotalsView,
    UsageTotalsView,
)
from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.execution.usage import total_usage


@dataclass
class _ToolDurations:
    durations: list[float] = field(default_factory=list)
    succeeded: int = 0
    total: float = 0.0


@dataclass
class ToolContributions:
    groups: dict[str, _ToolDurations] = field(default_factory=dict)

    def add(self, calls: tuple[ToolCallRecord, ...], direction: int = 1) -> None:
        for call in calls:
            if not math.isfinite(call.duration_ms):
                raise ValueError(f"Tool duration must be finite: {call.tool_name!r}")
            group = self.groups.setdefault(call.tool_name, _ToolDurations())
            if direction == 1:
                insort(group.durations, call.duration_ms)
            else:
                group.durations.pop(bisect_left(group.durations, call.duration_ms))
            group.succeeded += direction * int(call.error is None)
            group.total = sum(group.durations)
            if not group.durations:
                del self.groups[call.tool_name]

    def view(self) -> ToolTotalsView:
        rows = tuple(
            ToolStatisticsRowView(
                name=name,
                call_count=len(group.durations),
                succeeded_count=group.succeeded,
                failed_count=len(group.durations) - group.succeeded,
                total_duration_ms=max(0.0, group.total),
                mean_duration_ms=max(0.0, group.total) / len(group.durations),
                p95_duration_ms=group.durations[
                    math.ceil(len(group.durations) * 0.95) - 1
                ],
            )
            for name, group in sorted(
                self.groups.items(), key=lambda item: (-len(item[1].durations), item[0])
            )
        )
        return ToolTotalsView(
            call_count=sum(row.call_count for row in rows),
            succeeded_count=sum(row.succeeded_count for row in rows),
            failed_count=sum(row.failed_count for row in rows),
            by_name=rows,
        )


@dataclass
class UsageContributions:
    inputs: int = 0
    cached: int = 0
    writes: int = 0
    outputs: int = 0
    hits: int = 0
    bases: Counter[CostBasis] = field(default_factory=Counter)
    cost: float = 0.0

    def add(self, row: StepObservationView, direction: int = 1) -> None:
        usage = row.usage
        if usage is None:
            return
        self.inputs += direction * usage.input_tokens
        self.cached += direction * usage.cached_input_tokens
        self.writes += direction * usage.cache_write_input_tokens
        self.outputs += direction * usage.output_tokens
        self.hits += direction * int(usage.realized_cache_hit)
        self.bases[usage.cost_basis] += direction
        self.cost += direction * usage.total_cost

    def view(self) -> UsageTotalsView:
        # The shared algebra decides price availability, including NONE mixed
        # with one priced basis. Only the bounded set of bases is folded here.
        basis = total_usage(
            tuple(
                UsageMetrics(cost_basis=key)
                for key, count in self.bases.items()
                if count > 0
            )
        ).cost_basis
        return UsageTotalsView(
            input_tokens=self.inputs,
            cached_input_tokens=self.cached,
            cache_write_input_tokens=self.writes,
            uncached_input_tokens=max(0, self.inputs - self.cached),
            output_tokens=self.outputs,
            realized_hit_step_count=self.hits,
            cache_hit_rate=self.cached / self.inputs if self.inputs else 0.0,
            total_cost=max(0.0, self.cost) if basis is not CostBasis.NONE else 0.0,
            cost_basis=basis,
        )


@dataclass
class RunContributions:
    usage: UsageContributions = field(default_factory=UsageContributions)
    tools: ToolContributions = field(default_factory=ToolContributions)
    compute: int = 0
    measured_clocks: int = 0
    failed: int = 0

    def add(
        self,
        row: StepObservationView,
        calls: tuple[ToolCallRecord, ...],
        direction: int = 1,
    ) -> None:
        self.usage.add(row, direction)
        self.tools.add(calls, direction)
        for clock in (row.timing.inference_ms, row.timing.execution_ms):
            if clock is not None:
                self.compute += direction * clock
                self.measured_clocks += direction
        self.failed += direction * int(
            row.terminal.kind
            in {ObservedStepTerminalKind.FAILED, ObservedStepTerminalKind.ERROR}
        )
