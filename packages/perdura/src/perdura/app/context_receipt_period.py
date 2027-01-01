"""What a receipt states about any range of time, read from the rows of a Context."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from itertools import pairwise
from math import inf, nextafter
from typing import TypedDict

from perdura.abi.observability import FailedModelCallsView, MeasuredCostView
from perdura.abi.plugin.provider import CostBasis
from perdura.app.receipt_sums import (
    Group,
    ReceiptMeasures,
    ReceiptSums,
    work_facts,
)
from perdura.app.receipt_times import exchange_times, result_times
from perdura.contracts.dashboard.contexts import DashboardJobCostBasis
from perdura.contracts.dashboard.receipts import DashboardReceiptPeriod
from perdura.kernel.context.code_run_state import InferenceFigures
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelCall,
    ModelPrices,
    UsageTally,
    UsageTotal,
)
from perdura.primitive.identities import InferenceAddress, WorkItemId


def _range(values: tuple[float, ...], since: float, until: float) -> int:
    return bisect_left(values, until) - bisect_left(values, since)


@dataclass(frozen=True)
class ReceiptPeriodFacts:
    sums: ReceiptSums
    # The naming of each released Run, a model call of its own.
    named: tuple[tuple[InferenceAddress, float, ModelCall], ...]
    received: tuple[float, ...]
    answered: tuple[float, ...]
    # Everything a day is marked for that is neither a CodeRun nor an answer.
    recorded: tuple[float, ...]

    @classmethod
    def of(cls, rows: ContextRows) -> ReceiptPeriodFacts:
        received, answered = exchange_times(rows)
        return cls(
            sums=ReceiptSums.of(work_facts(rows)),
            named=tuple(
                (
                    InferenceAddress(str(naming.run_id)),
                    float(naming.at),
                    ModelCall(model_id=naming.model_id, usage=naming.usage),
                )
                for naming in rows.figures(INFERENCE, InferenceFigures)
                if naming.usage is not None and naming.run_id is not None
            ),
            received=received,
            answered=answered,
            recorded=tuple(
                sorted(
                    (
                        *received,
                        *answered,
                        *result_times(rows),
                    )
                )
            ),
        )

    @cached_property
    def _naming(self) -> Mapping[Group, tuple[tuple[float, ModelCall], ...]]:
        """The namings by item; one whose Run served several counts for each."""

        naming: defaultdict[Group, list[tuple[float, ModelCall]]] = defaultdict(list)
        for inference_id, at, call in self.named:
            scope = self.sums.inference_scopes.get(inference_id, ())
            for group in (None, *(((owner,) for owner in scope) if scope else ((),))):
                naming[group].append((at, call))
        return {group: tuple(calls) for group, calls in naming.items()}

    def _measures(self, group: Group) -> ReceiptMeasures:
        return ReceiptMeasures(self.sums, group, self._naming.get(group, ()))

    @cached_property
    def measures(self) -> ReceiptMeasures:
        return self._measures(None)

    @property
    def unowned(self) -> ReceiptMeasures:
        return self._measures(())

    @cached_property
    def work_measures(self) -> Mapping[WorkItemId, ReceiptMeasures]:
        owners = {
            group[0] for group in (*self.sums.groups, *self._naming) if group
        } | self.sums.bounds.keys()
        return {owner: self._measures((owner,)) for owner in owners}

    @property
    def work_code_run_bounds(self) -> Mapping[WorkItemId, tuple[str, str]]:
        return {
            owner: (first[1], last[1])
            for owner, (first, last) in self.sums.bounds.items()
        }

    @property
    def earliest_recorded_at(self) -> float | None:
        whole = self.sums.group(None)
        times = [
            *self.recorded[:1],
            *whole.started[:1],
            *whole.settled[:1],
            *(at for at, _ in whole.charges[:1]),
            *(start for start, _ in whole.active[:1]),
            *(fact.started_at for fact in self.sums.live),
            *(at for _, at, _ in self.named),
        ]
        return min(times, default=None)

    @property
    def latest_recorded_at(self) -> float | None:
        whole = self.sums.group(None)
        times = [
            *self.recorded[-1:],
            *(at for at, _ in whole.charges[-1:]),
            *(fact.started_at for fact in self.sums.live),
            *((self.sums.latest_at,) if self.sums.groups else ()),
            *(at for _, at, _ in self.named),
        ]
        return max(times, default=None)

    def has_recording(self, since: float, until: float) -> bool:
        return _range(self.recorded, since, until) > 0 or self.sums.has_event(
            since, until
        )


@dataclass(frozen=True, slots=True)
class ClosedReceiptTotals:
    """Settled all-time totals and time bounds of one closed Context."""

    earliest_at: float | None
    latest_at: float | None
    usage_totals: tuple[UsageTotal, ...]
    active_seconds: float
    code_run_count: int
    received_count: int
    answered_count: int

    @classmethod
    def of(cls, period: ReceiptPeriodFacts) -> ClosedReceiptTotals:
        latest_at = period.latest_recorded_at
        until = 0.0 if latest_at is None else nextafter(latest_at, inf)
        return cls(
            earliest_at=period.earliest_recorded_at,
            latest_at=latest_at,
            usage_totals=period.measures.usage(0.0, until).totals(),
            active_seconds=period.measures.seconds(0.0, until),
            code_run_count=period.measures.code_run_count(0.0, until),
            received_count=len(period.received),
            answered_count=len(period.answered),
        )

    def overlaps(self, since: float, until: float) -> bool:
        if self.latest_at is None or self.earliest_at is None:
            return False
        return self.latest_at >= since and self.earliest_at < until

    def lies_within(self, since: float, until: float) -> bool:
        if self.latest_at is None or self.earliest_at is None:
            return True
        return self.earliest_at >= since and self.latest_at < until


def _cost_basis(spend: JobSpend) -> DashboardJobCostBasis:
    if spend.total_cost is None:
        return DashboardJobCostBasis.UNKNOWN
    if spend.includes_subscription:
        return DashboardJobCostBasis.SUBSCRIPTION
    if spend.cost_basis is CostBasis.ESTIMATED:
        return DashboardJobCostBasis.ESTIMATED
    return DashboardJobCostBasis.BILLED


class SpendFields(TypedDict):
    """What a receipt states of a spend, by the names its views share."""

    input_tokens: int
    output_tokens: int
    cost_basis: DashboardJobCostBasis
    cost: float | None
    failed_calls: FailedModelCallsView
    measured_cost: MeasuredCostView
    unmeasured_call_count: int


def spend_fields(spend: JobSpend) -> SpendFields:
    return {
        "input_tokens": spend.usage.input_tokens or 0,
        "output_tokens": spend.usage.output_tokens or 0,
        "cost_basis": _cost_basis(spend),
        "cost": spend.total_cost,
        "failed_calls": spend.failed,
        "measured_cost": spend.measured_cost,
        "unmeasured_call_count": spend.unmeasured_calls,
    }


def receipt_period(
    sources: tuple[ReceiptPeriodFacts, ...],
    prices: ModelPrices,
    now: float,
    *,
    since: float,
    until: float,
    day_starts: tuple[float, ...],
    incomplete: bool,
    closed: tuple[ClosedReceiptTotals, ...] = (),
) -> DashboardReceiptPeriod:
    usage = UsageTally()
    for source in sources:
        usage.add_totals(source.measures.usage(since, until).totals())
    for settled in closed:
        usage.add_totals(settled.usage_totals)
    spend = usage.spend(prices)
    return DashboardReceiptPeriod(
        active_seconds=sum(
            source.measures.seconds(since, max(since, min(now, until)))
            for source in sources
        )
        + sum(settled.active_seconds for settled in closed),
        code_run_count=sum(
            source.measures.code_run_count(since, until) for source in sources
        )
        + sum(settled.code_run_count for settled in closed),
        **spend_fields(spend),
        received_count=sum(_range(source.received, since, until) for source in sources)
        + sum(settled.received_count for settled in closed),
        answered_count=sum(_range(source.answered, since, until) for source in sources)
        + sum(settled.answered_count for settled in closed),
        recorded_days=tuple(
            start
            for start, end in pairwise(day_starts)
            if any(source.has_recording(start, end) for source in sources)
        ),
        incomplete=incomplete,
    )
