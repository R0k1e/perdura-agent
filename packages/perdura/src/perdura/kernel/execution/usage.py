"""What a Context spent on provider calls, projected out of its records.

Every provider call is counted: the ones that answered a request, the ones it
made before and could not use, and the ones of a request that failed. They are
recorded on the Inference turn, beside what the provider reported.
`request_rows.recorded_requests` is the one walk over them and `UsageTally`
the one sum, so receipts, the usage view, the
hourly usage file, the wake ledger and the export cannot disagree about what a
Context consumed. A call whose provider reported nothing is counted as
unmeasured and nothing is estimated for it. Missing costs of measured calls can
be estimated from current prices the caller supplies.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction

from perdura.abi.execution.syscall import (
    OperationRecord,
)
from perdura.abi.observability import (
    FailedCallReason,
    FailedCallReasonView,
    FailedModelCallsView,
    MeasuredCostView,
)
from perdura.abi.plugin.provider import (
    CostBasis,
    ProviderModelMetadata,
    UsageMetrics,
)
from perdura.abi.plugin.provider_pricing import estimate_usage_cost
from perdura.kernel.context.code_run_state import (
    InferenceTurnRecord,
    TurnFigures,
)
from perdura.primitive.identities import (
    InferenceAddress,
)
from pydantic import BaseModel, ConfigDict

type ModelPriceLookup = Callable[[str], ProviderModelMetadata | None]


@dataclass(frozen=True)
class ModelPrices:
    by_id: Mapping[str, ProviderModelMetadata] = field(default_factory=dict)
    subscriptions: frozenset[str] = frozenset()


class ModelCall(BaseModel):
    """One provider call: what its provider reported and whether it failed.

    A failed call did not give its request an answer. `reason` is the code it
    was recorded with, None on a record written before codes were kept. An
    answer the Runtime could not run is no failed call: the provider answered.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str | None = None
    # None when the provider reported nothing.
    usage: UsageMetrics | None = None
    failed: bool = False
    reason: FailedCallReason | None = None


def _sum_optional(values: tuple[int | None, ...]) -> int | None:
    """Sum the components that were reported, or None when none of them were.

    A missing component is excluded from the sum rather than read as zero, so
    a total is None only when every contributing record was itself None for
    that field (USAGE-AUTH-005).
    """
    present = tuple(value for value in values if value is not None)
    if not present:
        return None
    return sum(present)


def total_usage(records: tuple[UsageMetrics, ...]) -> UsageMetrics:
    """Sum usage, keeping a cost only while every contribution shares a basis.

    A price-table charge and a local estimate answer different questions. Summed
    blindly they would read as one authoritative number, so a mixed total
    reports its tokens and withholds the cost.
    """
    if not records:
        return UsageMetrics()
    bases = {
        record.cost_basis
        for record in records
        if record.cost_basis is not CostBasis.NONE
    }
    unified_basis = bases.pop() if len(bases) == 1 else CostBasis.NONE
    priced = unified_basis is not CostBasis.NONE
    return UsageMetrics(
        input_tokens=_sum_optional(tuple(record.input_tokens for record in records)),
        cached_input_tokens=_sum_optional(
            tuple(record.cached_input_tokens for record in records)
        ),
        cache_write_input_tokens=_sum_optional(
            tuple(record.cache_write_input_tokens for record in records)
        ),
        output_tokens=_sum_optional(tuple(record.output_tokens for record in records)),
        total_tokens=_sum_optional(tuple(record.total_tokens for record in records)),
        reasoning_tokens=_sum_optional(
            tuple(record.reasoning_tokens for record in records)
        ),
        total_cost=(sum(record.total_cost for record in records) if priced else 0.0),
        cost_basis=unified_basis,
    )


def turn_calls(turn: InferenceTurnRecord | TurnFigures) -> tuple[ModelCall, ...]:
    """Every provider call one Inference turn made, in order."""

    failed = turn.failed_call_count
    return tuple(
        ModelCall(
            model_id=turn.model_id,
            usage=usage,
            failed=index < failed,
            reason=turn.failure_codes[index]
            if index < len(turn.failure_codes)
            else None,
        )
        for index, usage in enumerate(turn.usages)
    )


@dataclass(frozen=True)
class RecordedRequest:
    """The provider calls of one settled model request."""

    inference_id: InferenceAddress
    completed_at: float
    calls: tuple[ModelCall, ...]
    maintenance: bool = False
    duration_ms: int | None = None


_TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_tokens",
)
_NO_TOKENS = (0, 0, 0, 0, 0, 0)
_ZERO = Fraction(0)


class UsageGroup(BaseModel):
    """What the calls of one sum share, so their total can still be priced."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str | None = None
    cost_basis: CostBasis = CostBasis.NONE
    has_input: bool = False
    has_output: bool = False
    has_cached: bool = False
    failed: bool = False
    reason: FailedCallReason | None = None

    @classmethod
    def of(cls, call: ModelCall) -> UsageGroup:
        usage = call.usage or UsageMetrics()
        return cls.model_construct(
            model_id=call.model_id,
            cost_basis=usage.cost_basis,
            has_input=usage.input_tokens is not None,
            has_output=usage.output_tokens is not None,
            has_cached=usage.cached_input_tokens is not None,
            failed=call.failed,
            reason=call.reason,
        )

    @property
    def order(self) -> tuple[str, str, bool, bool, bool, bool, str]:
        return (
            self.model_id or "",
            self.cost_basis.value,
            self.has_input,
            self.has_output,
            self.has_cached,
            self.failed,
            self.reason or "",
        )


class UsageTotal(BaseModel):
    """Exact sums of the calls in one group."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    group: UsageGroup = UsageGroup()
    calls: int = 0
    unmeasured: int = 0
    cache_hits: int = 0
    tokens: tuple[int, int, int, int, int, int] = _NO_TOKENS
    # How many calls reported each token field; an unreported sum stays None.
    reported: tuple[int, int, int, int, int, int] = _NO_TOKENS
    cost: Fraction = _ZERO

    def metrics(self) -> UsageMetrics:
        values: dict[str, object] = {
            name: total if count else None
            for name, total, count in zip(
                _TOKEN_FIELDS, self.tokens, self.reported, strict=True
            )
        }
        return UsageMetrics.model_construct(
            None,
            **values,
            total_cost=float(self.cost),
            cost_basis=self.group.cost_basis,
        )


@dataclass
class _UsageSums:
    calls: int = 0
    unmeasured: int = 0
    cache_hits: int = 0
    tokens: list[int] = field(default_factory=lambda: [0] * 6)
    reported: list[int] = field(default_factory=lambda: [0] * 6)
    cost: Fraction = _ZERO


@dataclass(frozen=True)
class JobSpend:
    """What some provider calls spent: tokens and one cost that states its basis.

    `total_cost` is None exactly when `cost_basis` is NONE: some call has no
    price, so any sum would be a partial one. `usage` holds the token sums and
    the recorded cost while every priced call shares one basis.
    """

    usage: UsageMetrics
    total_cost: float | None
    cost_basis: CostBasis
    includes_subscription: bool = False
    # Every provider call, the failed ones included.
    model_calls: int = 0
    unmeasured_calls: int = 0
    cache_hits: int = 0
    failed: FailedModelCallsView = field(default_factory=FailedModelCallsView)
    # The cost without the calls that reported no usage.
    measured_cost: MeasuredCostView = field(default_factory=MeasuredCostView)


@dataclass
class UsageTally:
    """Combine provider calls exactly, so any partition sums to one figure."""

    groups: dict[UsageGroup, _UsageSums] = field(default_factory=dict)

    def _sums(self, group: UsageGroup) -> _UsageSums:
        sums = self.groups.get(group)
        if sums is None:
            sums = self.groups[group] = _UsageSums()
        return sums

    def add_calls(self, calls: Iterable[ModelCall]) -> None:
        for call in calls:
            sums = self._sums(UsageGroup.of(call))
            sums.calls += 1
            usage = None if call.usage is None else call.usage.measured
            if usage is None:
                sums.unmeasured += 1
                continue
            sums.cache_hits += bool(usage.cached_input_tokens)
            for index, name in enumerate(_TOKEN_FIELDS):
                value = getattr(usage, name)
                if value is not None:
                    sums.tokens[index] += value
                    sums.reported[index] += 1
            if usage.total_cost:
                sums.cost += Fraction(usage.total_cost)

    def add_totals(self, totals: Iterable[UsageTotal], sign: int = 1) -> None:
        for total in totals:
            sums = self._sums(total.group)
            sums.calls += sign * total.calls
            sums.unmeasured += sign * total.unmeasured
            sums.cache_hits += sign * total.cache_hits
            for index in range(6):
                sums.tokens[index] += sign * total.tokens[index]
                sums.reported[index] += sign * total.reported[index]
            if total.cost:
                sums.cost += total.cost if sign > 0 else -total.cost

    def totals(self) -> tuple[UsageTotal, ...]:
        return tuple(
            UsageTotal.model_construct(
                group=group,
                calls=sums.calls,
                unmeasured=sums.unmeasured,
                cache_hits=sums.cache_hits,
                tokens=tuple(sums.tokens),
                reported=tuple(sums.reported),
                cost=sums.cost,
            )
            for group, sums in sorted(
                self.groups.items(), key=lambda item: item[0].order
            )
            if sums.calls
        )

    def priced(
        self, prices: ModelPrices
    ) -> tuple[tuple[UsageTotal, UsageMetrics], ...]:
        """Each group with its usage, estimating a missing cost where possible."""
        return tuple(
            (
                total,
                price_recorded_usage(
                    total.metrics(), total.group.model_id, prices.by_id.get
                ),
            )
            for total in self.totals()
        )

    def spend(self, prices: ModelPrices | None = None) -> JobSpend:
        """Sum the calls. Without prices only recorded costs are stated.

        The cost is known only when every call has one, and an estimate in it
        makes it an estimate. Without any call nothing was measured, so it is
        unknown, not zero.
        """
        prices = ModelPrices() if prices is None else prices
        priced = self.priced(prices)
        usages = tuple(usage for _, usage in priced)
        total_cost, cost_basis = _known_cost(usages)
        return JobSpend(
            usage=total_usage(usages),
            total_cost=total_cost,
            cost_basis=cost_basis,
            includes_subscription=total_cost is not None
            and any(
                total.group.model_id in prices.subscriptions for total, _ in priced
            ),
            model_calls=sum(total.calls for total, _ in priced),
            unmeasured_calls=sum(total.unmeasured for total, _ in priced),
            cache_hits=sum(total.cache_hits for total, _ in priced),
            failed=_failed_calls(
                tuple(entry for entry in priced if entry[0].group.failed)
            ),
            measured_cost=_measured_cost(priced, prices),
        )


def _known_cost(usages: tuple[UsageMetrics, ...]) -> tuple[float | None, CostBasis]:
    """The sum of the costs when each part has one, and what it rests on."""

    bases = {usage.cost_basis for usage in usages}
    if not usages or CostBasis.NONE in bases:
        return None, CostBasis.NONE
    return (
        sum(usage.total_cost for usage in usages),
        CostBasis.ESTIMATED if CostBasis.ESTIMATED in bases else CostBasis.PRICE_TABLE,
    )


def _measured_cost(
    priced: tuple[tuple[UsageTotal, UsageMetrics], ...], prices: ModelPrices
) -> MeasuredCostView:
    measured = tuple(entry for entry in priced if entry[0].calls > entry[0].unmeasured)
    total_cost, cost_basis = _known_cost(tuple(usage for _, usage in measured))
    return MeasuredCostView(
        total_cost=total_cost,
        cost_basis=cost_basis,
        includes_subscription=total_cost is not None
        and any(total.group.model_id in prices.subscriptions for total, _ in measured),
    )


def _failed_calls(
    failed: tuple[tuple[UsageTotal, UsageMetrics], ...],
) -> FailedModelCallsView:
    reasons: Counter[FailedCallReason | None] = Counter()
    for total, _ in failed:
        reasons[total.group.reason] += total.calls
    usage = total_usage(tuple(usage for _, usage in failed))
    # An unmeasured call has no cost to state; the view counts it instead.
    total_cost, cost_basis = _known_cost(
        tuple(usage for total, usage in failed if total.calls > total.unmeasured)
    )
    return FailedModelCallsView(
        call_count=sum(total.calls for total, _ in failed),
        unmeasured_call_count=sum(total.unmeasured for total, _ in failed),
        input_tokens=usage.input_tokens or 0,
        cached_input_tokens=usage.cached_input_tokens or 0,
        cache_write_input_tokens=usage.cache_write_input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        total_cost=total_cost,
        cost_basis=cost_basis,
        by_reason=_reason_rows(reasons),
    )


def _reason_rows(
    reasons: Counter[FailedCallReason | None],
) -> tuple[FailedCallReasonView, ...]:
    return tuple(
        FailedCallReasonView(reason=reason, call_count=count)
        for reason, count in sorted(
            reasons.items(), key=lambda item: (-item[1], item[0] or "")
        )
    )


def sum_failed_calls(views: Iterable[FailedModelCallsView]) -> FailedModelCallsView:
    """Add failed parts that were already summed, such as the hours of a file."""

    held = tuple(views)
    reasons: Counter[FailedCallReason | None] = Counter()
    for view in held:
        for row in view.by_reason:
            reasons[row.reason] += row.call_count
    measured = tuple(
        view for view in held if view.call_count > view.unmeasured_call_count
    )
    priced = bool(measured) and all(view.total_cost is not None for view in measured)
    estimated = any(view.cost_basis is CostBasis.ESTIMATED for view in measured)
    return FailedModelCallsView(
        call_count=sum(view.call_count for view in held),
        unmeasured_call_count=sum(view.unmeasured_call_count for view in held),
        input_tokens=sum(view.input_tokens for view in held),
        cached_input_tokens=sum(view.cached_input_tokens for view in held),
        cache_write_input_tokens=sum(view.cache_write_input_tokens for view in held),
        output_tokens=sum(view.output_tokens for view in held),
        total_cost=sum(view.total_cost or 0.0 for view in measured) if priced else None,
        cost_basis=CostBasis.NONE
        if not priced
        else CostBasis.ESTIMATED
        if estimated
        else CostBasis.PRICE_TABLE,
        by_reason=_reason_rows(reasons),
    )


def spend_of(calls: Iterable[ModelCall], prices: ModelPrices | None = None) -> JobSpend:
    tally = UsageTally()
    tally.add_calls(calls)
    return tally.spend(prices)


def turn_duration_ms(turn: InferenceTurnRecord | TurnFigures) -> int | None:
    if turn.requested_at is None:
        return None
    return max(0, round((turn.completed_at - turn.requested_at) * 1000))


def price_recorded_usage(
    usage: UsageMetrics, model_id: str | None, resolve_price: ModelPriceLookup
) -> UsageMetrics:
    """Estimate missing cost from the current price of the recorded model."""
    if usage.cost_basis is not CostBasis.NONE or model_id is None:
        return usage
    model = resolve_price(model_id)
    if model is None:
        return usage
    # Use the ordinary input rate when the adapter reported total input
    # and output but gave no breakdown of cached input.
    priced_usage = (
        usage
        if usage.cached_input_tokens is not None
        else usage.model_copy(update={"cached_input_tokens": 0})
    )
    estimate = estimate_usage_cost(priced_usage, model)
    return usage.model_copy(
        update={
            "total_cost": estimate.total_cost,
            "cost_basis": estimate.cost_basis,
        }
    )


def operation_duration_ms(operation: OperationRecord) -> int | None:
    """Return how long one operation took, or None while it has not settled.

    Syscall Messages are stamped with the host clock, so this is a real
    duration. Step lifecycle clocks are derived and cannot supply one.
    """
    if operation.terminal_at is None:
        return None
    return max(0, round((operation.terminal_at - operation.requested_at) * 1000))


__all__ = [
    "JobSpend",
    "ModelCall",
    "ModelPriceLookup",
    "ModelPrices",
    "RecordedRequest",
    "UsageGroup",
    "UsageTally",
    "UsageTotal",
    "operation_duration_ms",
    "price_recorded_usage",
    "spend_of",
    "sum_failed_calls",
    "total_usage",
    "turn_calls",
    "turn_duration_ms",
]
