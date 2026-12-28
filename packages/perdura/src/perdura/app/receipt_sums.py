"""What the work of one Context took and spent, summed from its rows.

One question reads the figures of every model answer and every CodeRun of the
Context, one query for each kind and no row body. Nothing is kept between two questions, and no Command writes a figure for a receipt.

A CodeRun that served several items counts in full toward each of them; the
Context counts it once. Active time is the length of a union of intervals: of all
work for the Context, of the work that served it for an item, and of the first
without every item's for the work that served none. So items at work at once can
add up to more than the Context, and time no item covers is never counted twice.
Elapsed time adds the pauses: the gap between work that ended and the next
belongs to the items both served.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from math import inf

from perdura.app.code_run_facts import code_ms
from perdura.kernel.context.archived_code_run import ArchivedCodeRunFigures
from perdura.kernel.context.code_run_state import (
    CodeRunFigures,
    TurnFigures,
    code_run_public_execution_id,
    inference_turn_public_id,
)
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    INFERENCE,
    TURN,
)
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelCall,
    ModelPrices,
    UsageTally,
    turn_calls,
    turn_duration_ms,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import InferenceAddress, WorkItemId

type Span = tuple[float, float]
type Scope = tuple[WorkItemId, ...]
type CodeRunRef = tuple[int, str]
# None is the whole Context, () the work that served no item, and one item its own.
type Group = Scope | None


@dataclass(frozen=True, slots=True)
class WorkFact:
    """One CodeRun with the model answer that wrote it, or an answer without code."""

    code_run_id: str | None
    number: int
    inference_id: InferenceAddress | None
    scope: Scope
    started_at: float
    # None while the code runs.
    ended_at: float | None
    measured_seconds: float
    answered_at: float | None
    calls: tuple[ModelCall, ...]


def _of_code_run(
    record: CodeRunFigures,
    turn: TurnFigures | None,
    archived: ArchivedCodeRunFigures | None,
) -> WorkFact:
    began = None if turn is None else turn.requested_at
    ran = code_ms(record, archived) or 0
    return WorkFact(
        code_run_id=str(record.code_run_id),
        number=record.seq,
        inference_id=code_run_public_execution_id(record),
        scope=record.work_item_ids,
        started_at=float(record.submitted_at if began is None else began),
        ended_at=None if record.settled_at is None else float(record.settled_at),
        measured_seconds=(ran + (_answer_ms(turn) if turn else 0)) / 1000,
        answered_at=None if turn is None else float(turn.completed_at),
        calls=() if turn is None else turn_calls(turn),
    )


def _of_answer(turn: TurnFigures) -> WorkFact:
    ended = float(turn.completed_at)
    return WorkFact(
        code_run_id=None,
        number=turn.seq,
        inference_id=inference_turn_public_id(turn),
        scope=turn.work_item_ids,
        started_at=ended if turn.requested_at is None else float(turn.requested_at),
        ended_at=ended,
        measured_seconds=_answer_ms(turn) / 1000,
        answered_at=ended,
        calls=turn_calls(turn),
    )


def _answer_ms(turn: TurnFigures) -> int:
    return turn_duration_ms(turn) or 0


def work_facts(rows: RowReader, *, after: int | None = None) -> tuple[WorkFact, ...]:
    """All work of the Context in the order it ended, the running code last."""

    if after is None:
        turns = {turn.message_id: turn for turn in rows.figures(TURN, TurnFigures)}
        runs = rows.figures(CODE_RUN_RECORD, CodeRunFigures)
    else:
        page = RowPage(after=after)
        inferences = {
            admission.origin.operation_id for _, admission in rows.page(INFERENCE, page)
        }
        turns = {
            turn.message_id: TurnFigures.model_validate(turn)
            for _, turn in rows.page(TURN, page)
            if turn.inference_id in inferences
        }
        runs = tuple(
            CodeRunFigures.model_validate(record)
            for _, record in rows.page(CODE_RUN_RECORD, page)
            if record.inference_id is None or record.inference_id in inferences
        )
    archived = {
        archive.code_run_id: archive
        for archive in rows.figures(CODE_RUN_ARCHIVE, ArchivedCodeRunFigures)
    }
    facts = [
        _of_code_run(
            record,
            None
            if record.turn_message_id is None
            else turns.pop(record.turn_message_id, None),
            archived.get(record.code_run_id),
        )
        for record in runs
    ]
    facts.extend(_of_answer(turn) for turn in turns.values())
    return tuple(
        sorted(
            facts,
            key=lambda fact: (
                inf if fact.ended_at is None else fact.ended_at,
                fact.number,
            ),
        )
    )


def merged(spans: Iterable[Span]) -> tuple[Span, ...]:
    joined: list[Span] = []
    for start, end in sorted(spans):
        if joined and joined[-1][1] >= start:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        elif start < end:
            joined.append((start, end))
    return tuple(joined)


def _without(spans: tuple[Span, ...], covered: tuple[Span, ...]) -> tuple[Span, ...]:
    """The parts of merged spans that no other merged span covers."""

    left: list[Span] = []
    for start, end in spans:
        first = bisect_right(covered, start, key=lambda span: span[1])
        last = bisect_left(covered, end, key=lambda span: span[0])
        for held_from, held_to in covered[first:last]:
            if start < held_from:
                left.append((start, held_from))
            start = held_to
        if start < end:
            left.append((start, end))
    return tuple(left)


def _overlap(spans: tuple[Span, ...], since: float, until: float) -> float:
    if since >= until:
        return 0.0
    first = bisect_right(spans, since, key=lambda span: span[1])
    last = bisect_left(spans, until, key=lambda span: span[0])
    return sum(min(end, until) - max(start, since) for start, end in spans[first:last])


def _within(times: tuple[float, ...], since: float, until: float) -> int:
    return max(0, bisect_left(times, until) - bisect_left(times, since))


@dataclass(frozen=True)
class _GroupSums:
    started: tuple[float, ...] = ()
    settled: tuple[float, ...] = ()
    active: tuple[Span, ...] = ()
    elapsed: tuple[Span, ...] = ()
    charges: tuple[tuple[float, tuple[ModelCall, ...]], ...] = ()

    def charged(self, since: float, until: float) -> Iterable[tuple[ModelCall, ...]]:
        first, last = (
            bisect_left(self.charges, at, key=lambda charge: charge[0])
            for at in (since, until)
        )
        return (calls for _, calls in self.charges[first:last])


@dataclass
class _GroupParts:
    started: list[float] = field(default_factory=list)
    settled: list[float] = field(default_factory=list)
    active: list[Span] = field(default_factory=list)
    elapsed: list[Span] = field(default_factory=list)
    charges: list[tuple[float, tuple[ModelCall, ...]]] = field(default_factory=list)

    def sums(self) -> _GroupSums:
        return _GroupSums(
            started=tuple(sorted(self.started)),
            settled=tuple(sorted(self.settled)),
            active=merged(self.active),
            elapsed=merged(self.elapsed),
            charges=tuple(sorted(self.charges, key=lambda charge: charge[0])),
        )


_NOTHING = _GroupSums()


@dataclass(frozen=True)
class ReceiptSums:
    """The settled work of one Context by group, with the code that still runs."""

    groups: Mapping[Group, _GroupSums]
    # When any item was at work.
    owned: tuple[Span, ...]
    live: tuple[WorkFact, ...]
    # First and last CodeRun of each item, the running ones included.
    bounds: Mapping[WorkItemId, tuple[CodeRunRef, CodeRunRef]]
    # The items every CodeRun of an Inference served.
    inference_scopes: Mapping[InferenceAddress, Scope]
    latest_at: float
    latest_settled_at: float | None
    # The items of the CodeRun that settled last.
    last_scope: Scope

    @classmethod
    def of(cls, facts: tuple[WorkFact, ...]) -> ReceiptSums:
        """Sum facts given in the order their work ended."""

        parts: defaultdict[Group, _GroupParts] = defaultdict(_GroupParts)
        bounds: dict[WorkItemId, tuple[CodeRunRef, CodeRunRef]] = {}
        scopes: dict[InferenceAddress, Scope] = {}
        live: list[WorkFact] = []
        through, last_scope, latest_settled = 0.0, (), None
        for fact in facts:
            if fact.code_run_id is not None:
                ref = (fact.number, fact.code_run_id)
                for owner in fact.scope:
                    first, last = bounds.get(owner, (ref, ref))
                    bounds[owner] = min(first, ref), max(last, ref)
            if fact.inference_id is not None:
                prior = scopes.get(fact.inference_id, fact.scope)
                scopes[fact.inference_id] = tuple(
                    owner for owner in prior if owner in fact.scope
                )
            if fact.ended_at is None:
                live.append(fact)
                continue
            own = tuple((owner,) for owner in fact.scope) or ((),)
            for group in (None, *own):
                part = parts[group]
                part.started.append(fact.started_at)
                if fact.code_run_id is not None:
                    part.settled.append(fact.ended_at)
                if fact.answered_at is not None:
                    part.charges.append((fact.answered_at, fact.calls))
                part.active.append(
                    (
                        fact.started_at,
                        min(fact.ended_at, fact.started_at + fact.measured_seconds),
                    )
                )
            if fact.scope:
                carried = tuple(owner for owner in fact.scope if owner in last_scope)
                if carried and through < fact.started_at:
                    for group in (None, *((owner,) for owner in carried)):
                        parts[group].elapsed.append((through, fact.started_at))
                for group in (None, *own):
                    parts[group].elapsed.append((fact.started_at, fact.ended_at))
            through = fact.ended_at
            if fact.code_run_id is not None:
                last_scope, latest_settled = fact.scope, fact.ended_at
        groups = {group: part.sums() for group, part in parts.items()}
        owned = merged(
            span for group, sums in groups.items() if group for span in sums.active
        )
        if () in groups:
            groups[()] = replace(
                groups[()], active=_without(groups[None].active, owned)
            )
        return cls(
            groups=groups,
            owned=owned,
            live=tuple(live),
            bounds=bounds,
            inference_scopes=scopes,
            latest_at=through,
            latest_settled_at=latest_settled,
            last_scope=last_scope,
        )

    def group(self, group: Group) -> _GroupSums:
        return self.groups.get(group, _NOTHING)

    def has_event(self, since: float, until: float) -> bool:
        """Whether code started or settled, or a model answered, in the range."""

        whole = self.group(None)
        return (
            _within(whole.started, since, until) > 0
            or _within(whole.settled, since, until) > 0
            or any(True for _ in whole.charged(since, until))
            or any(since <= fact.started_at < until for fact in self.live)
        )


@dataclass(frozen=True)
class ReceiptMeasures:
    """The figures of one group over a range of time."""

    sums: ReceiptSums
    group: Group
    # When an Inference of the group was named, and the call that named it.
    naming: tuple[tuple[float, ModelCall], ...] = ()

    @property
    def live(self) -> tuple[WorkFact, ...]:
        if self.group is None:
            return self.sums.live
        return tuple(
            fact
            for fact in self.sums.live
            if (self.group[0] in fact.scope if self.group else not fact.scope)
        )

    def code_run_count(self, since: float, until: float) -> int:
        return _within(self.sums.group(self.group).settled, since, until)

    def seconds(self, since: float, until: float) -> float:
        """Time the group was at work; what runs side by side counts once."""

        spans = self.sums.group(self.group).active
        if self.group == ():
            # An item whose code runs covers every instant from its start on.
            until = min(
                (until, *(fact.started_at for fact in self.sums.live if fact.scope))
            )
        if not self.live:
            return _overlap(spans, since, until)
        start = max(since, min(fact.started_at for fact in self.live))
        if start >= until:
            return _overlap(spans, since, until)
        # Code that runs covers every instant from its start on.
        running = until - start
        if self.group == ():
            running = _overlap(
                _without(((start, until),), self.sums.owned), start, until
            )
        return _overlap(spans, since, start) + running

    def elapsed(self, since: float, until: float) -> float:
        """Time the group's items were held; for the Context, any item."""

        spans = self.sums.group(self.group).elapsed
        total = _overlap(spans, since, until)
        held = tuple(fact for fact in self.live if self.group or fact.scope)
        if not held:
            return total
        through = self.sums.latest_at
        owners = self.group or tuple(owner for fact in held for owner in fact.scope)
        start = min(fact.started_at for fact in held)
        if any(owner in self.sums.last_scope for owner in owners):
            start = min(start, through)
        start = max(start, since)
        if start >= until:
            return total
        return _overlap(spans, since, start) + (until - start)

    def usage(self, since: float, until: float) -> UsageTally:
        tally = UsageTally()
        for calls in self.sums.group(self.group).charged(since, until):
            tally.add_calls(calls)
        for fact in self.live:
            if fact.answered_at is not None and since <= fact.answered_at < until:
                tally.add_calls(fact.calls)
        tally.add_calls(call for at, call in self.naming if since <= at < until)
        return tally

    def spend(self, prices: ModelPrices, since: float, until: float) -> JobSpend:
        return self.usage(since, until).spend(prices)

    def was_at_work(self, since: float, until: float, now: float) -> bool:
        """Whether anything of the group started, ended, answered or ran then."""

        sums = self.sums.group(self.group)
        return (
            _within(sums.started, since, until) > 0
            or _within(sums.settled, since, until) > 0
            or any(True for _ in sums.charged(since, until))
            or _overlap(sums.active, since, until) > 0
            or any(since <= at < until for at, _ in self.naming)
            or any(
                since <= fact.started_at < until
                or max(since, fact.started_at) < min(now, until)
                or (fact.answered_at is not None and since <= fact.answered_at < until)
                for fact in self.live
            )
        )


__all__ = [
    "Group",
    "ReceiptMeasures",
    "ReceiptSums",
    "Scope",
    "Span",
    "WorkFact",
    "merged",
    "work_facts",
]
