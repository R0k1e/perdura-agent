"""Disjoint Work accounting over a single Context's materialized evidence."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Set
from dataclasses import dataclass, field

from perdura.app.receipt_code_run_facts import (
    ReceiptSpendInputs,
    receipt_code_run_facts,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelPriceLookup,
    summarize_spend,
)
from perdura.kernel.legacy import runs as legacy_runs
from perdura.primitive.identities import InferenceAddress, LogPosition, WorkItemId

type WorkScope = tuple[WorkItemId, ...]


@dataclass(frozen=True)
class WorkAccountingBucket:
    work_item_ids: WorkScope
    elapsed_seconds: float
    executing_seconds: float
    waiting_seconds: float
    code_run_count: int
    spend: JobSpend


@dataclass(frozen=True)
class WorkItemAccounting:
    position: LogPosition
    total: WorkAccountingBucket
    buckets: tuple[WorkAccountingBucket, ...]


@dataclass
class _Totals:
    elapsed: float = 0
    executing: float = 0
    code_runs: int = 0
    inputs: ReceiptSpendInputs = field(default_factory=ReceiptSpendInputs)

    def bucket(
        self, scope: WorkScope, resolve_price: ModelPriceLookup, subscriptions: Set[str]
    ) -> WorkAccountingBucket:
        return WorkAccountingBucket(
            work_item_ids=scope,
            elapsed_seconds=self.elapsed,
            executing_seconds=self.executing,
            waiting_seconds=max(0.0, self.elapsed - self.executing),
            code_run_count=self.code_runs,
            spend=summarize_spend(
                self.inputs.priced(resolve_price),
                includes_subscription=not self.inputs.models.isdisjoint(subscriptions),
            ),
        )


def project_work_item_accounting(
    state: ContextState,
    *,
    start: float,
    end: float,
    resolve_price: ModelPriceLookup,
    subscriptions: Set[str] = frozenset(),
    scope_of: Callable[[WorkScope], WorkScope] = lambda scope: scope,
    exclusive_only: bool = False,
) -> WorkItemAccounting:
    """Charge each CodeRun, provider call, and elapsed interval once.

    A gap between two CodeRuns with the same evidenced scope belongs to that
    scope. A gap across unlike scopes, or with no adjoining CodeRun, is unassigned.
    """

    def bucket_scope(scope: WorkScope) -> WorkScope:
        return () if exclusive_only and len(scope) > 1 else scope

    buckets: defaultdict[WorkScope, _Totals] = defaultdict(_Totals)
    scopes_by_run: defaultdict[InferenceAddress, set[WorkScope]] = defaultdict(set)
    through = start
    previous_scope: WorkScope = ()
    for fact in receipt_code_run_facts(state):
        scope = scope_of(fact.work_item_ids)
        if fact.inference_id is not None:
            scopes_by_run[fact.inference_id].add(scope)
        own_start = min(end, max(through, float(fact.started_at)))
        own_end = max(own_start, min(end, float(fact.terminal_at or end)))
        gap = own_start - through
        if gap:
            gap_scope = scope if scope == previous_scope else ()
            buckets[bucket_scope(gap_scope)].elapsed += gap
        elapsed = own_end - own_start
        totals = buckets[bucket_scope(scope)]
        totals.elapsed += elapsed
        if fact.measured_seconds is None:
            totals.executing += elapsed
        else:
            totals.executing += min(elapsed, fact.measured_seconds)
            totals.code_runs += fact.code_run_id is not None
        for charge in fact.charges:
            totals.inputs.add(charge.model_id, charge.calls)
        previous_scope, through = scope, own_end
    buckets[()].elapsed += max(0.0, end - through)

    for entry in legacy_runs.run_names(state):
        if entry.record.usage is None:
            continue
        scopes = scopes_by_run[InferenceAddress(str(entry.run_id))]
        scope = next(iter(scopes)) if len(scopes) == 1 else ()
        bucket = buckets[bucket_scope(scope)]
        bucket.inputs.add(entry.record.model_id, (entry.record.usage,))
    measured_buckets = tuple(
        totals.bucket(scope, resolve_price, subscriptions)
        for scope, totals in sorted(buckets.items())
    )
    total = WorkAccountingBucket(
        work_item_ids=(),
        elapsed_seconds=sum(item.elapsed_seconds for item in measured_buckets),
        executing_seconds=sum(item.executing_seconds for item in measured_buckets),
        waiting_seconds=sum(item.waiting_seconds for item in measured_buckets),
        code_run_count=sum(item.code_run_count for item in measured_buckets),
        spend=summarize_spend(
            tuple(
                usage
                for item in buckets.values()
                for usage in item.inputs.priced(resolve_price)
            ),
            includes_subscription=any(
                item.spend.includes_subscription for item in measured_buckets
            ),
        ),
    )
    return WorkItemAccounting(
        position=state.log_position, total=total, buckets=measured_buckets
    )
