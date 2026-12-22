"""Settled receipt measures in sparse UTC buckets with exact running totals.

Each occupied bucket keeps its own evidence and, for the whole Context, for
CodeRuns that served no item and for every item present in it, exact running
totals through that bucket. A CodeRun that served several items counts in full
toward each of them; the Context totals count it once. A range reads the
totals at its two inner bucket boundaries and the exact evidence of at most
two partial edge buckets, so its cost does not grow with the length of the
range or of the history.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from math import ceil, floor, inf

from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.app.receipt_code_run_facts import (
    ReceiptCharge,
    ReceiptCodeRunFact,
    receipt_code_run_facts,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import ModelPriceLookup, price_recorded_usage
from perdura.primitive.identities import InferenceAddress, WorkItemId
from pydantic import BaseModel, ConfigDict

# Civil midnights can fall anywhere in a UTC bucket. All calculations keep
# the original clocks and only consult exact evidence in intersecting edges.
BUCKET_SECONDS = 900

type Span = tuple[float, float]
type Scope = tuple[WorkItemId, ...]
type CodeRunRef = tuple[int, str]
type UsageKey = tuple[str | None, CostBasis, bool, bool, bool]

_ZERO = Fraction(0)
_TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_tokens",
)
_NO_TOKENS = (0, 0, 0, 0, 0, 0)


def bucket_start(at: float) -> int:
    return floor(at / BUCKET_SECONDS) * BUCKET_SECONDS


def bucket_spans(start: float, end: float) -> Iterator[tuple[int, Span]]:
    while start < end:
        bucket = bucket_start(start)
        stop = min(end, bucket + BUCKET_SECONDS)
        yield bucket, (start, stop)
        start = stop


def merge_spans(spans: Iterable[Span]) -> tuple[Span, ...]:
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and merged[-1][1] >= start:
            previous_start, previous_end = merged.pop()
            start, end = previous_start, max(end, previous_end)
        merged.append((start, end))
    return tuple(merged)


def overlap(spans: tuple[Span, ...], since: float, until: float) -> float:
    first = bisect_right(spans, since, key=lambda span: span[1])
    last = bisect_left(spans, until, key=lambda span: span[0])
    return sum(min(end, until) - max(start, since) for start, end in spans[first:last])


class ActiveSpans(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    spans: tuple[Span, ...] = ()
    seconds: float = 0.0

    def adding(self, spans: list[Span]) -> ActiveSpans:
        if not spans:
            return self
        merged = merge_spans((*self.spans, *spans))
        return ActiveSpans.model_construct(
            spans=merged, seconds=sum(end - start for start, end in merged)
        )


def _usage_key(model_id: str | None, usage: UsageMetrics) -> UsageKey:
    return (
        model_id,
        usage.cost_basis,
        usage.input_tokens is not None,
        usage.output_tokens is not None,
        usage.cached_input_tokens is not None,
    )


def _key_order(key: UsageKey) -> tuple[bool, str, str, bool, bool, bool]:
    model_id, basis, has_input, has_output, has_cached = key
    return (
        model_id is None,
        model_id or "",
        basis.value,
        has_input,
        has_output,
        has_cached,
    )


class UsageTotal(BaseModel):
    """Exact sums of the calls in one spend group."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str | None = None
    cost_basis: CostBasis = CostBasis.NONE
    has_input: bool = False
    has_output: bool = False
    has_cached: bool = False
    calls: int = 0
    tokens: tuple[int, int, int, int, int, int] = _NO_TOKENS
    # How many calls reported each token field; an unreported sum stays None.
    reported: tuple[int, int, int, int, int, int] = _NO_TOKENS
    cost: Fraction = _ZERO

    @property
    def key(self) -> UsageKey:
        return (
            self.model_id,
            self.cost_basis,
            self.has_input,
            self.has_output,
            self.has_cached,
        )

    def metrics(self) -> UsageMetrics:
        values: dict[str, object] = {
            name: total if count else None
            for name, total, count in zip(
                _TOKEN_FIELDS, self.tokens, self.reported, strict=True
            )
        }
        # One unpriced call keeps its figure; a sum of unpriced calls has none.
        priced = self.cost_basis is not CostBasis.NONE or self.calls == 1
        values["total_cost"] = float(self.cost) if priced else 0.0
        values["cost_basis"] = self.cost_basis
        return UsageMetrics.model_construct(None, **values)


@dataclass
class _UsageSums:
    calls: int = 0
    tokens: list[int] = field(default_factory=lambda: [0] * 6)
    reported: list[int] = field(default_factory=lambda: [0] * 6)
    cost: Fraction = _ZERO


@dataclass
class UsageTally:
    """Combine spend groups exactly, so any partition sums to one figure."""

    groups: dict[UsageKey, _UsageSums] = field(default_factory=dict)

    def _sums(self, key: UsageKey) -> _UsageSums:
        sums = self.groups.get(key)
        if sums is None:
            sums = self.groups[key] = _UsageSums()
        return sums

    def add_calls(self, model_id: str | None, calls: Iterable[UsageMetrics]) -> None:
        for usage in calls:
            sums = self._sums(_usage_key(model_id, usage))
            sums.calls += 1
            for index, name in enumerate(_TOKEN_FIELDS):
                value = getattr(usage, name)
                if value is not None:
                    sums.tokens[index] += value
                    sums.reported[index] += 1
            if usage.total_cost:
                sums.cost += Fraction(usage.total_cost)

    def add_totals(self, totals: Iterable[UsageTotal], sign: int = 1) -> None:
        for total in totals:
            sums = self._sums(total.key)
            sums.calls += sign * total.calls
            for index in range(6):
                sums.tokens[index] += sign * total.tokens[index]
                sums.reported[index] += sign * total.reported[index]
            if total.cost:
                sums.cost += total.cost if sign > 0 else -total.cost

    def totals(self) -> tuple[UsageTotal, ...]:
        return tuple(
            UsageTotal.model_construct(
                model_id=key[0],
                cost_basis=key[1],
                has_input=key[2],
                has_output=key[3],
                has_cached=key[4],
                calls=sums.calls,
                tokens=tuple(sums.tokens),
                reported=tuple(sums.reported),
                cost=sums.cost,
            )
            for key, sums in sorted(
                self.groups.items(), key=lambda item: _key_order(item[0])
            )
            if sums.calls
        )

    @property
    def models(self) -> set[str]:
        return {
            key[0]
            for key, sums in self.groups.items()
            if sums.calls and key[0] is not None
        }

    def priced(self, resolve_price: ModelPriceLookup) -> tuple[UsageMetrics, ...]:
        return tuple(
            price_recorded_usage(total.metrics(), total.model_id, resolve_price)
            for total in self.totals()
        )


class ReceiptTotals(BaseModel):
    """Exact measures of one group, summed over a run of buckets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_runs: int = 0
    # Started and settled CodeRuns and scheduled shell starts in the Context.
    events: int = 0
    # Evidence of any CodeRun whose Work includes the item.
    markers: int = 0
    active: Fraction = _ZERO
    # Context active time joined with scheduled shell time.
    combined: Fraction = _ZERO
    elapsed: Fraction = _ZERO
    usage: tuple[UsageTotal, ...] = ()

    def _combined(self, other: ReceiptTotals, sign: int) -> ReceiptTotals:
        if not other.usage:
            usage = self.usage
        else:
            tally = UsageTally()
            tally.add_totals(self.usage)
            tally.add_totals(other.usage, sign)
            usage = tally.totals()
        return ReceiptTotals.model_construct(
            code_runs=self.code_runs + sign * other.code_runs,
            events=self.events + sign * other.events,
            markers=self.markers + sign * other.markers,
            active=self.active + sign * other.active,
            combined=self.combined + sign * other.combined,
            elapsed=self.elapsed + sign * other.elapsed,
            usage=usage,
        )

    def plus(self, other: ReceiptTotals) -> ReceiptTotals:
        return self._combined(other, 1)

    def minus(self, other: ReceiptTotals) -> ReceiptTotals:
        return self._combined(other, -1)


_NO_TOTALS = ReceiptTotals()


class OwnerTotals(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: WorkItemId
    totals: ReceiptTotals


class ReceiptScopeBucket(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: Scope = ()
    started: tuple[float, ...] = ()
    terminal: tuple[float, ...] = ()
    # Ends of model calls that submitted no code.
    answered: tuple[float, ...] = ()
    active: ActiveSpans = ActiveSpans()
    elapsed: ActiveSpans = ActiveSpans()
    unowned_active: ActiveSpans = ActiveSpans()
    charges: tuple[ReceiptCharge, ...] = ()
    first: CodeRunRef | None = None
    last: CodeRunRef | None = None
    # Distinct execution addresses with CodeRuns in this scope. The retained
    # bucket field name matches existing serialized receipt caches.
    runs: tuple[InferenceAddress, ...] = ()


class ReceiptBucket(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    active: ActiveSpans = ActiveSpans()
    scopes: tuple[ReceiptScopeBucket, ...] = ()
    scheduled: ActiveSpans = ActiveSpans()
    combined: ActiveSpans | None = None
    shell_started: tuple[float, ...] = ()
    # Running totals through this bucket, inclusive.
    context: ReceiptTotals = ReceiptTotals()
    unowned: ReceiptTotals = ReceiptTotals()
    owners: tuple[OwnerTotals, ...] = ()

    def owner_totals(self, owner: WorkItemId) -> ReceiptTotals | None:
        for entry in self.owners:
            if entry.owner == owner:
                return entry.totals
        return None


def _bucket_totals(
    bucket: ReceiptBucket, usage: Mapping[Scope | None, UsageTally]
) -> tuple[ReceiptTotals, ReceiptTotals, dict[WorkItemId, ReceiptTotals]]:
    """One bucket's own measures for the Context, unowned work and each item.

    Spend comes from the caller, which derives it without rereading every
    charge already in the bucket.
    """

    def spent(group: Scope | None) -> tuple[UsageTotal, ...]:
        tally = usage.get(group)
        return () if tally is None else tally.totals()

    unowned_parts = [part for part in bucket.scopes if not part.scope]
    context = ReceiptTotals.model_construct(
        code_runs=sum(len(part.terminal) for part in bucket.scopes),
        events=sum(len(part.started) + len(part.terminal) for part in bucket.scopes)
        + len(bucket.shell_started),
        markers=0,
        active=Fraction(bucket.active.seconds),
        combined=Fraction(
            (bucket.active if bucket.combined is None else bucket.combined).seconds
        ),
        elapsed=sum((Fraction(part.elapsed.seconds) for part in bucket.scopes), _ZERO),
        usage=spent(None),
    )
    unowned = ReceiptTotals.model_construct(
        code_runs=sum(len(part.terminal) for part in unowned_parts),
        events=0,
        markers=0,
        active=sum(
            (Fraction(part.unowned_active.seconds) for part in unowned_parts), _ZERO
        ),
        combined=_ZERO,
        elapsed=sum((Fraction(part.elapsed.seconds) for part in unowned_parts), _ZERO),
        usage=spent(()),
    )
    # Each part names the items its CodeRuns served, and each item counts it in
    # full; the Context totals above count it once. Per item: CodeRuns, evidence
    # markers, active and elapsed seconds.
    held: dict[WorkItemId, tuple[int, int, Fraction, Fraction]] = {}
    for part in bucket.scopes:
        if not part.scope:
            continue
        own = (
            len(part.terminal),
            len(part.started)
            + len(part.terminal)
            + len(part.active.spans)
            + len(part.charges),
            Fraction(part.active.seconds),
            Fraction(part.elapsed.seconds),
        )
        for owner in part.scope:
            prior = held.get(owner)
            held[owner] = (
                own
                if prior is None
                else (
                    prior[0] + own[0],
                    prior[1] + own[1],
                    prior[2] + own[2],
                    prior[3] + own[3],
                )
            )
    owners = {
        owner: ReceiptTotals.model_construct(
            code_runs=code_runs,
            events=0,
            markers=markers,
            active=active,
            combined=_ZERO,
            elapsed=elapsed,
            usage=spent((owner,)),
        )
        for owner, (code_runs, markers, active, elapsed) in held.items()
    }
    return context, unowned, owners


@dataclass
class _ScopeChanges:
    started: list[float] = field(default_factory=list)
    terminal: list[float] = field(default_factory=list)
    answered: list[float] = field(default_factory=list)
    active: list[Span] = field(default_factory=list)
    elapsed: list[Span] = field(default_factory=list)
    unowned_active: list[Span] = field(default_factory=list)
    charges: list[ReceiptCharge] = field(default_factory=list)
    refs: list[CodeRunRef] = field(default_factory=list)
    runs: set[InferenceAddress] = field(default_factory=set)

    def apply(self, previous: ReceiptScopeBucket) -> ReceiptScopeBucket:
        charges = previous.charges
        if self.charges:
            charges = tuple(
                sorted(
                    (*charges, *self.charges),
                    key=lambda charge: charge.terminal_at,
                )
            )
        refs = tuple(ref for ref in (previous.first, previous.last) if ref is not None)
        bounds = (*refs, *self.refs)
        return ReceiptScopeBucket.model_construct(
            scope=previous.scope,
            started=tuple(sorted((*previous.started, *self.started))),
            terminal=tuple(sorted((*previous.terminal, *self.terminal))),
            answered=tuple(sorted((*previous.answered, *self.answered))),
            active=previous.active.adding(self.active),
            elapsed=previous.elapsed.adding(self.elapsed),
            unowned_active=previous.unowned_active.adding(self.unowned_active),
            charges=charges,
            first=min(bounds, default=None),
            last=max(bounds, default=None),
            runs=tuple(sorted(set(previous.runs) | self.runs)),
        )


@dataclass
class _BucketChanges:
    active: list[Span] = field(default_factory=list)
    scheduled: list[Span] = field(default_factory=list)
    shell_started: set[float] = field(default_factory=set)
    scopes: dict[Scope, _ScopeChanges] = field(
        default_factory=lambda: defaultdict(_ScopeChanges)
    )

    def apply(self, previous: ReceiptBucket) -> ReceiptBucket:
        scopes = {part.scope: part for part in previous.scopes}
        for scope, delta in self.scopes.items():
            scopes[scope] = delta.apply(
                scopes[scope]
                if scope in scopes
                else ReceiptScopeBucket.model_construct(scope=scope)
            )
        active = previous.active.adding(self.active)
        scheduled = previous.scheduled.adding(self.scheduled)
        return ReceiptBucket.model_construct(
            active=active,
            scopes=tuple(scopes[scope] for scope in sorted(scopes)),
            scheduled=scheduled,
            combined=active.adding(list(scheduled.spans)) if scheduled.spans else None,
            shell_started=tuple(
                sorted(set(previous.shell_started) | self.shell_started)
            ),
            context=previous.context,
            unowned=previous.unowned,
            owners=previous.owners,
        )


def _whole_bounds(since: float, until: float) -> tuple[float, float]:
    """The bucket starts of the buckets that lie wholly inside a range."""
    low = since if since == -inf else ceil(since / BUCKET_SECONDS) * BUCKET_SECONDS
    high = until if until == inf else bucket_start(until)
    return low, high


@dataclass(frozen=True)
class ReceiptBuckets:
    starts: tuple[int, ...] = ()
    values: tuple[ReceiptBucket, ...] = ()
    owner_starts: Mapping[WorkItemId, tuple[int, ...]] = field(default_factory=dict)
    work_bounds: Mapping[WorkItemId, tuple[CodeRunRef, CodeRunRef]] = field(
        default_factory=dict
    )
    run_scopes: Mapping[InferenceAddress, Scope] = field(default_factory=dict)
    latest_at: float = 0.0
    latest_terminal_at: float = 0.0
    latest_shell_at: float | None = None
    last_number: int | None = None
    last_settled: tuple[float, int] = (0.0, -1)
    last_scope: Scope = ()
    # One read asks several measures of the same range of this snapshot.
    _ranges: dict[tuple[Scope | None, float, float], ReceiptTotals] = field(
        default_factory=dict, compare=False, repr=False
    )

    @property
    def settled_count(self) -> int:
        return self.values[-1].context.code_runs if self.values else 0

    @property
    def rows(self) -> tuple[tuple[int, ReceiptBucket], ...]:
        return tuple(zip(self.starts, self.values, strict=True))

    @classmethod
    def from_state(cls, state: ContextState) -> ReceiptBuckets:
        return cls.from_rows(
            cls().adding(
                tuple(
                    fact
                    for fact in receipt_code_run_facts(state)
                    if fact.terminal_at is not None
                )
            )
        )

    @classmethod
    def from_rows(cls, rows: Iterable[tuple[int, ReceiptBucket]]) -> ReceiptBuckets:
        ordered = tuple(sorted(rows, key=lambda row: row[0]))
        return cls()._merged(ordered, ordered)

    def _merged(
        self,
        changes: tuple[tuple[int, ReceiptBucket], ...],
        ordered: tuple[tuple[int, ReceiptBucket], ...] | None = None,
    ) -> ReceiptBuckets:
        if ordered is not None:
            starts = tuple(start for start, _ in ordered)
            values = tuple(bucket for _, bucket in ordered)
        else:
            starts, values = self.starts, self.values
            for start, value in changes:
                index = bisect_left(starts, start)
                exists = index < len(starts) and starts[index] == start
                if not exists:
                    starts = (*starts[:index], start, *starts[index:])
                values = (*values[:index], value, *values[index + int(exists) :])
        owner_starts = dict(self.owner_starts)
        work_bounds = dict(self.work_bounds)
        run_scopes = dict(self.run_scopes)
        latest_at = self.latest_at
        latest_terminal_at = self.latest_terminal_at
        latest_shell_at = self.latest_shell_at
        last_number, last_scope = self.last_number, self.last_scope
        last_settled = self.last_settled
        for start, bucket in changes:
            for entry in bucket.owners:
                held = owner_starts.get(entry.owner, ())
                index = bisect_left(held, start)
                if index == len(held) or held[index] != start:
                    owner_starts[entry.owner] = (*held[:index], start, *held[index:])
            if bucket.shell_started:
                latest_shell_at = max(
                    bucket.shell_started[-1],
                    bucket.shell_started[-1]
                    if latest_shell_at is None
                    else latest_shell_at,
                )
            for part in bucket.scopes:
                if part.started:
                    latest_at = max(latest_at, part.started[-1])
                if part.terminal:
                    latest_terminal_at = max(latest_terminal_at, part.terminal[-1])
                if part.answered:
                    latest_at = max(latest_at, part.answered[-1])
                if part.first is not None and part.last is not None:
                    for owner in part.scope:
                        first, last = work_bounds.get(owner, (part.first, part.last))
                        work_bounds[owner] = (
                            min(first, part.first),
                            max(last, part.last),
                        )
                    number = part.last[0]
                    last_number = max(number, last_number or 0)
                    settled = (part.terminal[-1], number)
                    if settled > last_settled:
                        last_settled, last_scope = settled, part.scope
                for run in part.runs:
                    # A Run's naming belongs to the items all its CodeRuns served.
                    prior = run_scopes.get(run, part.scope)
                    run_scopes[run] = tuple(
                        owner for owner in prior if owner in part.scope
                    )
        return ReceiptBuckets(
            starts=starts,
            values=values,
            owner_starts=owner_starts,
            work_bounds=work_bounds,
            run_scopes=run_scopes,
            latest_at=max(latest_at, latest_terminal_at),
            latest_terminal_at=latest_terminal_at,
            latest_shell_at=latest_shell_at,
            last_number=last_number,
            last_settled=last_settled,
            last_scope=last_scope,
        )

    def with_rows(
        self, changes: tuple[tuple[int, ReceiptBucket], ...]
    ) -> ReceiptBuckets:
        return self._merged(changes) if self.starts else self.from_rows(changes)

    def adding(
        self, facts: tuple[ReceiptCodeRunFact, ...], shells: tuple[Span, ...] = ()
    ) -> tuple[tuple[int, ReceiptBucket], ...]:
        if not facts and not shells:
            return ()
        changes: defaultdict[int, _BucketChanges] = defaultdict(_BucketChanges)
        through = self.latest_at
        previous_scope = self.last_scope
        for fact in facts:
            terminal = fact.terminal_at
            if terminal is None:
                raise ValueError("Receipt buckets keep only settled CodeRuns")
            start = fact.started_at
            scope = fact.work_item_ids
            changes[bucket_start(start)].scopes[scope].started.append(start)
            settled = changes[bucket_start(terminal)].scopes[scope]
            if fact.code_run_id is None:
                settled.answered.append(terminal)
            else:
                settled.terminal.append(terminal)
                settled.refs.append((fact.number, fact.code_run_id))
            if fact.inference_id is not None:
                settled.runs.add(fact.inference_id)
            for charge in fact.charges:
                changes[bucket_start(charge.terminal_at)].scopes[scope].charges.append(
                    charge
                )
            if fact.active_until is not None:
                for at, span in bucket_spans(start, fact.active_until):
                    changes[at].active.append(span)
                    changes[at].scopes[scope].active.append(span)

            # Elapsed accounting advances in the order CodeRuns settled. A
            # CodeRun's own interval belongs to the items it served and the
            # gap before it to the items both neighbouring CodeRuns served.
            # Each instant lands in one part, so the parts never overlap;
            # outside every item, elapsed is the remainder.
            own_start = max(start, through)
            own_end = max(own_start, terminal)
            if scope:
                owned_start = own_start
                if scope == previous_scope:
                    owned_start = through
                elif carried := tuple(o for o in scope if o in previous_scope):
                    for at, span in bucket_spans(through, own_start):
                        changes[at].scopes[carried].elapsed.append(span)
                for at, span in bucket_spans(owned_start, own_end):
                    changes[at].scopes[scope].elapsed.append(span)
            else:
                active_end = min(own_end, own_start + (fact.measured_seconds or 0.0))
                for at, span in bucket_spans(own_start, active_end):
                    changes[at].scopes[scope].unowned_active.append(span)
            through, previous_scope = own_end, scope
        for start, end in shells:
            changes[bucket_start(start)].shell_started.add(start)
            for at, span in bucket_spans(start, end):
                changes[at].scheduled.append(span)
        return self._cumulated(
            {start: delta.apply(self.at(start)) for start, delta in changes.items()},
            changes,
        )

    def _own_usage(
        self, start: int, delta: _BucketChanges | None
    ) -> dict[Scope | None, UsageTally]:
        """A bucket's spend: what it held before plus the charges now added.

        What it held is the difference of exact running totals, so adding a
        charge never rereads the charges already in the bucket.
        """
        usage: defaultdict[Scope | None, UsageTally] = defaultdict(UsageTally)
        index = bisect_left(self.starts, start)
        if index < len(self.starts) and self.starts[index] == start:
            held = self.values[index]
            usage[None].add_totals(held.context.usage)
            usage[None].add_totals(self.cumulative(None, start).usage, -1)
            usage[()].add_totals(held.unowned.usage)
            usage[()].add_totals(self.cumulative((), start).usage, -1)
            for entry in held.owners:
                scope = (entry.owner,)
                usage[scope].add_totals(entry.totals.usage)
                usage[scope].add_totals(self.cumulative(scope, start).usage, -1)
        if delta is not None:
            for scope, changes in delta.scopes.items():
                groups = (None, *((owner,) for owner in scope)) if scope else (None, ())
                for charge in changes.charges:
                    for group in groups:
                        usage[group].add_calls(charge.model_id, charge.calls)
        return usage

    def _cumulated(
        self, contents: dict[int, ReceiptBucket], deltas: Mapping[int, _BucketChanges]
    ) -> tuple[tuple[int, ReceiptBucket], ...]:
        """Recompute running totals from the first changed bucket onward.

        Settlement lands in the latest buckets, so this normally touches only
        the buckets it changed; a fact dated before later buckets rewrites
        the running totals of each later bucket once.
        """
        first = min(contents)
        index = bisect_left(self.starts, first)
        walk = sorted({*self.starts[index:], *contents})
        previous = self.values[index - 1] if index else None
        context = _NO_TOTALS if previous is None else previous.context
        unowned = _NO_TOTALS if previous is None else previous.unowned
        running: dict[WorkItemId, ReceiptTotals] = {}
        rows = []
        for start in walk:
            content = contents.get(start)
            if content is None:
                content = self.at(start)
            own_context, own_unowned, own_owners = _bucket_totals(
                content, self._own_usage(start, deltas.get(start))
            )
            context = context.plus(own_context)
            unowned = unowned.plus(own_unowned)
            owners = []
            for owner in sorted(own_owners):
                prior = running.get(owner)
                if prior is None:
                    prior = self.cumulative((owner,), first)
                running[owner] = prior.plus(own_owners[owner])
                owners.append(
                    OwnerTotals.model_construct(owner=owner, totals=running[owner])
                )
            rows.append(
                (
                    start,
                    ReceiptBucket.model_construct(
                        active=content.active,
                        scopes=content.scopes,
                        scheduled=content.scheduled,
                        combined=content.combined,
                        shell_started=content.shell_started,
                        context=context,
                        unowned=unowned,
                        owners=tuple(owners),
                    ),
                )
            )
        return tuple(rows)

    def at(self, start: int) -> ReceiptBucket:
        index = bisect_left(self.starts, start)
        if index < len(self.starts) and self.starts[index] == start:
            return self.values[index]
        return ReceiptBucket()

    def cumulative(self, group: Scope | None, before: float) -> ReceiptTotals:
        """Running totals over every bucket that starts before a time.

        The group None is the whole Context, () is the CodeRuns that served
        no item and a one-item scope is every CodeRun that served that item.
        """
        if not group:
            index = bisect_left(self.starts, before) - 1
            if index < 0:
                return _NO_TOTALS
            bucket = self.values[index]
            return bucket.context if group is None else bucket.unowned
        (owner,) = group
        held = self.owner_starts.get(owner, ())
        index = bisect_left(held, before) - 1
        if index < 0:
            return _NO_TOTALS
        totals = self.at(held[index]).owner_totals(owner)
        return _NO_TOTALS if totals is None else totals

    def whole_totals(
        self, group: Scope | None, since: float, until: float
    ) -> ReceiptTotals:
        """Totals of the buckets wholly inside a range, from two boundaries."""
        low, high = _whole_bounds(since, until)
        if low >= high:
            return _NO_TOTALS
        key = (group, low, high)
        totals = self._ranges.get(key)
        if totals is None:
            totals = self.cumulative(group, high)
            before = self.cumulative(group, low)
            if before is not _NO_TOTALS:
                totals = totals.minus(before)
            if len(self._ranges) >= 4096:
                self._ranges.clear()
            self._ranges[key] = totals
        return totals

    def edges(self, since: float, until: float) -> tuple[ReceiptBucket, ...]:
        """The occupied buckets a range covers only in part."""
        if since >= until:
            return ()
        starts = []
        if since != -inf and bucket_start(since) < since:
            starts.append(bucket_start(since))
        if until != inf and bucket_start(until) < until:
            last = bucket_start(until)
            if not starts or starts[0] != last:
                starts.append(last)
        return tuple(
            self.values[index]
            for start in starts
            if (index := bisect_left(self.starts, start)) < len(self.starts)
            and self.starts[index] == start
        )
