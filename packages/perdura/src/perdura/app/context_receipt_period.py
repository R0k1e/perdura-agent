"""Indexed facts for the Dashboard's dated reading of work."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cached_property
from itertools import pairwise

from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.app.channel_use_cases import reader_endpoints
from perdura.app.receipt_buckets import (
    ReceiptBuckets,
    ReceiptScopeBucket,
    ReceiptTotals,
    Scope,
    UsageTally,
    overlap,
)
from perdura.app.receipt_code_run_facts import ReceiptCharge, ReceiptCodeRunFact
from perdura.contracts.dashboard.contexts import DashboardJobCostBasis
from perdura.contracts.dashboard.receipts import DashboardReceiptPeriod
from perdura.kernel.communication.attention_queries import is_delivery
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.communication.read_index import communication_index
from perdura.kernel.communication.stored_messages import ExchangeTimes
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.execution.usage import JobSpend, ModelPrices, summarize_spend
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunNameRecord
from perdura.primitive.identities import InferenceAddress, OccurredAt, WorkItemId


def _range(values: tuple[float, ...], since: float, until: float) -> int:
    return bisect_left(values, until) - bisect_left(values, since)


def _charge_slice(
    charges: tuple[ReceiptCharge, ...], since: float, until: float
) -> tuple[int, int]:
    return (
        bisect_left(charges, since, key=lambda charge: charge.terminal_at),
        bisect_left(charges, until, key=lambda charge: charge.terminal_at),
    )


@dataclass(frozen=True)
class ReceiptMeasures:
    """Exact measures of one group over a range.

    Whole buckets come from the running totals at two boundaries; at most two
    edge buckets contribute their exact evidence inside the range.
    """

    buckets: ReceiptBuckets
    scope: Scope | None
    # The CodeRuns still running, by number.
    live: tuple[ReceiptCodeRunFact, ...]
    naming: tuple[tuple[float, RunNameRecord], ...]
    code_only: bool = False

    def _matches(self, part: ReceiptScopeBucket) -> bool:
        if self.scope is None:
            return True
        if not self.scope:
            return not part.scope
        return self.scope[0] in part.scope

    def _whole(self, since: float, until: float) -> ReceiptTotals:
        return self.buckets.whole_totals(self.scope, since, until)

    def code_run_count(self, since: float, until: float) -> int:
        return self._whole(since, until).code_runs + sum(
            _range(part.terminal, since, until)
            for bucket in self.buckets.edges(since, until)
            for part in bucket.scopes
            if self._matches(part)
        )

    def _settled_seconds(self, since: float, until: float) -> float:
        whole = self._whole(since, until)
        edges = self.buckets.edges(since, until)
        if self.scope is None:
            total = whole.active if self.code_only else whole.combined
            for bucket in edges:
                spans = (
                    bucket.active
                    if self.code_only or bucket.combined is None
                    else bucket.combined
                )
                total += Fraction(overlap(spans.spans, since, until))
            return float(total)
        total = whole.active
        for bucket in edges:
            for part in bucket.scopes:
                if self._matches(part):
                    spans = part.active if self.scope else part.unowned_active
                    total += Fraction(overlap(spans.spans, since, until))
        return float(total)

    def seconds(self, since: float, until: float) -> float:
        if self.live:
            start = max(since, min(live.started_at for live in self.live))
            if self.scope == ():
                start = max(start, self.buckets.latest_at)
            if start < until:
                # The live intervals cover every instant from its start
                # to the observation bound, including any settled overlap.
                return self._settled_seconds(since, start) + (until - start)
        return self._settled_seconds(since, until)

    def elapsed(self, since: float, until: float) -> float:
        """Elapsed time of the group; for the Context, the time any item held.

        Each instant enters one scope part, so the Context counts it once
        however many items it served.
        """
        exact = self._whole(since, until).elapsed
        for bucket in self.buckets.edges(since, until):
            for part in bucket.scopes:
                if self._matches(part):
                    exact += Fraction(overlap(part.elapsed.spans, since, until))
        total = float(exact)
        held = tuple(live for live in self.live if self.scope or live.work_item_ids)
        if held:
            through = self.buckets.latest_at
            started = max(through, min(live.started_at for live in held))
            # The gap before the live CodeRuns belongs to an item both they and
            # the latest settled one served; for the Context, to any such item.
            carried = (
                self.scope[0] in self.buckets.last_scope
                if self.scope
                else any(
                    owner in self.buckets.last_scope
                    for live in held
                    for owner in live.work_item_ids
                )
            )
            start = through if carried else started
            total += max(0.0, until - max(start, since))
        return total

    def usage(self, since: float, until: float) -> UsageTally:
        tally = UsageTally()
        tally.add_totals(self._whole(since, until).usage)
        for bucket in self.buckets.edges(since, until):
            for part in bucket.scopes:
                if self._matches(part):
                    first, last = _charge_slice(part.charges, since, until)
                    for charge in part.charges[first:last]:
                        tally.add_calls(charge.model_id, charge.calls)
        for live in self.live:
            for charge in live.charges:
                if since <= charge.terminal_at < until:
                    tally.add_calls(charge.model_id, charge.calls)
        for at, name in self.naming:
            if since <= at < until and name.usage is not None:
                tally.add_calls(name.model_id, (name.usage,))
        return tally

    def priced_usage(
        self, prices: ModelPrices, since: float, until: float
    ) -> tuple[tuple[UsageMetrics, ...], bool]:
        tally = self.usage(since, until)
        return tally.priced(prices.by_id.get), not tally.models.isdisjoint(
            prices.subscriptions
        )

    def spend(self, prices: ModelPrices, since: float, until: float) -> JobSpend:
        requests, subscription = self.priced_usage(prices, since, until)
        return summarize_spend(requests, includes_subscription=subscription)


@dataclass(frozen=True)
class ReceiptPeriodFacts:
    buckets: ReceiptBuckets
    measures: ReceiptMeasures
    named_runs: tuple[tuple[InferenceAddress, float, RunNameRecord], ...]
    received: tuple[float, ...]
    answered: tuple[float, ...]
    recorded: tuple[float, ...]

    @cached_property
    def work_code_run_bounds(self) -> Mapping[WorkItemId, tuple[str, str]]:
        bounds = dict(self.buckets.work_bounds)
        for live in self.measures.live:
            if live.code_run_id is None:
                continue
            ref = (live.number, live.code_run_id)
            for owner in live.work_item_ids:
                first, last = bounds.get(owner, (ref, ref))
                bounds[owner] = min(ref, first), max(ref, last)
        return {owner: (first[1], last[1]) for owner, (first, last) in bounds.items()}

    @cached_property
    def _naming_by_scope(
        self,
    ) -> Mapping[Scope, tuple[tuple[float, RunNameRecord], ...]]:
        if not self.named_runs:
            return {}
        names = {run_id for run_id, _, _ in self.named_runs}
        by_run = {
            run_id: scope
            for run_id in names
            if (scope := self.buckets.run_scopes.get(run_id)) is not None
        }
        for live in self.measures.live:
            if live.inference_id is None or live.inference_id not in names:
                continue
            prior = by_run.get(live.inference_id, live.work_item_ids)
            by_run[live.inference_id] = tuple(
                owner for owner in prior if owner in live.work_item_ids
            )
        naming: defaultdict[Scope, list[tuple[float, RunNameRecord]]] = defaultdict(
            list
        )
        for run_id, at, record in self.named_runs:
            # Each item every CodeRun of the Run served counts its naming in full.
            scope = by_run.get(run_id, ())
            for group in ((owner,) for owner in scope) if scope else ((),):
                naming[group].append((at, record))
        return {scope: tuple(entries) for scope, entries in naming.items()}

    @cached_property
    def work_measures(self) -> Mapping[WorkItemId, ReceiptMeasures]:
        naming = self._naming_by_scope
        owners = self.work_code_run_bounds.keys() | {
            scope[0] for scope in naming if scope
        }
        live = self.measures.live
        return {
            owner: ReceiptMeasures(
                self.buckets,
                (owner,),
                tuple(fact for fact in live if owner in fact.work_item_ids),
                naming.get((owner,), ()),
            )
            for owner in owners
        }

    @property
    def unowned(self) -> ReceiptMeasures:
        return ReceiptMeasures(
            self.buckets,
            (),
            tuple(fact for fact in self.measures.live if not fact.work_item_ids),
            self._naming_by_scope.get((), ()),
        )

    @property
    def code_run_measures(self) -> ReceiptMeasures:
        return replace(self.measures, code_only=True)

    @property
    def latest_code_run_at(self) -> OccurredAt | None:
        started = [live.started_at for live in self.measures.live]
        if not started and self.buckets.last_number is None:
            return None
        return OccurredAt(max((self.buckets.latest_terminal_at, *started)))

    @property
    def latest_recorded_at(self) -> float | None:
        shell = self.buckets.latest_shell_at
        last = max(
            (*self.recorded[-1:], *(() if shell is None else (shell,))), default=None
        )
        if self.buckets.last_number is None:
            return last
        return max(self.buckets.latest_at, last if last is not None else 0.0)

    def has_recording(self, since: float, until: float) -> bool:
        if _range(self.recorded, since, until):
            return True
        if self.buckets.whole_totals(None, since, until).events:
            return True
        return any(
            _range(bucket.shell_started, since, until)
            or any(
                _range(part.started, since, until)
                or _range(part.terminal, since, until)
                or _range(part.answered, since, until)
                for part in bucket.scopes
            )
            for bucket in self.buckets.edges(since, until)
        )

    def has_work_activity(
        self, owner: WorkItemId, since: float, until: float, now: float
    ) -> bool:
        if any(
            owner in live.work_item_ids
            and (
                since <= live.started_at < until
                or max(since, live.started_at) < min(now, until)
                or any(since <= charge.terminal_at < until for charge in live.charges)
            )
            for live in self.measures.live
        ):
            return True
        measures = self.work_measures.get(owner)
        if measures is not None and any(
            since <= at < until for at, _ in measures.naming
        ):
            return True
        if self.buckets.whole_totals((owner,), since, until).markers:
            return True
        for bucket in self.buckets.edges(since, until):
            for part in bucket.scopes:
                if owner not in part.scope:
                    continue
                first, last = _charge_slice(part.charges, since, until)
                if (
                    first < last
                    or _range(part.started, since, until)
                    or _range(part.terminal, since, until)
                    or overlap(part.active.spans, since, until) > 0
                ):
                    return True
        return False

    @classmethod
    def from_state(
        cls,
        state: ContextState,
        kept: ReceiptBuckets | None = None,
        exchange: ExchangeTimes | None = None,
    ) -> "ReceiptPeriodFacts":
        """The period facts of one state.

        `exchange` is what the readers were sent and answered, read from the
        store for a current view; a complete state derives it itself.
        """
        if kept is None:
            kept = ReceiptBuckets.from_state(state)
        live = (
            *(
                ReceiptCodeRunFact.from_step(
                    state, legacy_steps.step_by_id(state, step_id)
                )
                for step_id in legacy_steps.active_step_ids(state)
            ),
            *(
                ReceiptCodeRunFact.from_record(state, record)
                for record in state.code_runs.records
                if record.settled_at is None
            ),
        )
        received, answered = _exchange_times(state) if exchange is None else exchange

        recorded: set[float] = {*received, *answered}
        recorded.update(fact.started_at for fact in live)
        recorded.update(
            version.occurred_at for version in work_results(state).versions()
        )
        recorded.update(
            head.completed_at for item in state.work.items for head in item.results
        )

        named_runs = []
        for entry in legacy_runs.run_names(state):
            if entry.record.usage is None:
                continue
            native = state.code_runs.admission_for_legacy_run(entry.run_id)
            if native is not None and native.lifecycle is not None:
                at = native.lifecycle.settled_at or native.admitted_at
            else:
                run = run_by_id(state, entry.run_id)
                at = run.settled_at or run.admitted_at
            if at is not None:
                named_runs.append(
                    (InferenceAddress(str(entry.run_id)), float(at), entry.record)
                )
        return cls(
            buckets=kept,
            measures=ReceiptMeasures(
                kept, None, live, tuple((at, record) for _, at, record in named_runs)
            ),
            named_runs=tuple(named_runs),
            received=tuple(sorted(received)),
            answered=tuple(sorted(answered)),
            recorded=tuple(sorted(recorded)),
        )


def _exchange_times(state: ContextState) -> ExchangeTimes:
    index = communication_index(state.communication)
    readers = reader_endpoints(state)
    received: list[OccurredAt] = []
    answered: list[OccurredAt] = []
    for message in state.communication.all_messages():
        if index.members(message.channel_id).isdisjoint(readers):
            continue
        if is_delivery(index, message, state.record.context_id):
            received.append(message.occurred_at)
        elif (
            isinstance(message.content, InteractionResponseContent)
            and not message.content.answered_by_policy
            and message.sender_endpoint_id in readers
        ):
            answered.append(message.occurred_at)
    return ExchangeTimes(tuple(received), tuple(answered))


def receipt_period(
    sources: tuple[ReceiptPeriodFacts, ...],
    prices: ModelPrices,
    now: float,
    *,
    since: float,
    until: float,
    day_starts: tuple[float, ...],
    incomplete: bool,
) -> DashboardReceiptPeriod:
    usage = []
    subscription = False
    for source in sources:
        priced, uses_subscription = source.measures.priced_usage(prices, since, until)
        usage.extend(priced)
        subscription |= uses_subscription
    spend = summarize_spend(tuple(usage), includes_subscription=subscription)
    return DashboardReceiptPeriod(
        active_seconds=sum(
            source.measures.seconds(since, max(since, min(now, until)))
            for source in sources
        ),
        code_run_count=sum(
            source.measures.code_run_count(since, until) for source in sources
        ),
        input_tokens=spend.usage.input_tokens or 0,
        output_tokens=spend.usage.output_tokens or 0,
        cost=spend.total_cost,
        cost_basis=DashboardJobCostBasis.UNKNOWN
        if spend.total_cost is None
        else DashboardJobCostBasis.SUBSCRIPTION
        if spend.includes_subscription
        else DashboardJobCostBasis.ESTIMATED
        if spend.cost_basis is CostBasis.ESTIMATED
        else DashboardJobCostBasis.BILLED,
        received_count=sum(_range(source.received, since, until) for source in sources),
        answered_count=sum(_range(source.answered, since, until) for source in sources),
        recorded_days=tuple(
            start
            for start, end in pairwise(day_starts)
            if any(source.has_recording(start, end) for source in sources)
        ),
        incomplete=incomplete,
    )
