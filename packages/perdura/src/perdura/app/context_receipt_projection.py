"""The activity record of one receipt: its facts, and the CodeRuns between them."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from itertools import accumulate, pairwise

from perdura.app.code_run_fact import CodeRunFact
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityAssociationAvailability,
    DashboardWorkActivityAssociations,
    DashboardWorkActivityCodeRun,
    DashboardWorkActivityCodeRunDetail,
    DashboardWorkActivityCodeRunOutcome,
    DashboardWorkActivityEventFired,
    DashboardWorkActivityItem,
    DashboardWorkActivityPlanAssociations,
    DashboardWorkActivityResultAssociations,
)
from perdura.kernel.context.code_run_state import (
    CodeRunFigures,
    code_run_id_of,
    code_run_public_execution_id,
    event_code_command_id,
)
from perdura.kernel.context.inference_parts import first_part
from perdura.kernel.context.rows import shown_inference
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import LogPosition, MessageId, OccurredAt


@dataclass(frozen=True)
class ReceiptCodeRunIndex:
    """The CodeRuns a receipt counts between its facts, in submission order."""

    ordered: tuple[CodeRunFigures, ...]
    times: tuple[OccurredAt, ...]
    # The input that woke the Inference of each CodeRun.
    wakers: tuple[MessageId | None, ...]
    positions: dict[str, int]

    @classmethod
    def of(
        cls, rows: RowReader, served: Iterable[CodeRunFigures]
    ) -> ReceiptCodeRunIndex:
        ordered = tuple(sorted(served, key=lambda run: (run.submitted_at, run.seq)))
        woken_by = {
            identity: None
            if (woken := shown_inference(rows, identity)) is None
            else first_part(rows, woken.origin).input_message_id
            for run in ordered
            if (identity := code_run_public_execution_id(run)) is not None
        }
        wakers = tuple(
            run.fired_message_id
            if run.fired_message_id is not None
            else (
                None
                if (identity := code_run_public_execution_id(run)) is None
                else woken_by[identity]
            )
            for run in ordered
        )
        return cls(
            ordered=ordered,
            times=tuple(run.submitted_at for run in ordered),
            wakers=wakers,
            positions={str(run.code_run_id): at for at, run in enumerate(ordered)},
        )


async def receipt_code_run_groups(
    facts: tuple[DashboardWorkActivityItem, ...],
    index: ReceiptCodeRunIndex | None,
    *,
    code_run: Callable[[str], Awaitable[CodeRunFact]],
    position_of: Callable[[MessageId], Awaitable[LogPosition | None]],
) -> tuple[tuple[DashboardWorkActivityItem, ...], dict[MessageId, int]]:
    """Resolve one CodeRun per interval between receipt facts."""
    if len(facts) < 2 or index is None:
        return facts, {}
    fired_code_runs = {
        str(code_run_id_of(event_code_command_id(fact.message_id))): fact.message_id
        for fact in facts
        if isinstance(fact, DashboardWorkActivityEventFired)
    }
    wakers = tuple(
        waker if waker is not None else fired_code_runs.get(str(run.code_run_id))
        for run, waker in zip(index.ordered, index.wakers, strict=True)
    )
    wake_boundaries = tuple(
        accumulate((left != right for left, right in pairwise(wakers)), initial=0)
    )
    stop = next(
        (
            index.positions.get(str(fact.code_run_id))
            for fact in facts
            if isinstance(fact, DashboardWorkActivityCodeRunOutcome)
        ),
        None,
    )
    groups: list[DashboardWorkActivityItem] = []
    counts: dict[MessageId, int] = {}
    start = 0
    for fact in facts:
        end = bisect_right(index.times, fact.recorded_at, lo=start)
        if start < end and index.times[end - 1] == fact.recorded_at:
            # Equal wall times still order by committed source position.
            before = bisect_left(index.times, fact.recorded_at, lo=start, hi=end)
            while before < end:
                tied = await code_run(str(index.ordered[before].code_run_id))
                source = await position_of(tied.submitted_message_id)
                if source is None or source >= fact.source_seq:
                    break
                before += 1
            end = before
        first_index = start + int(stop == start)
        last_index = end - 1 - int(stop == end - 1)
        count = end - start - int(stop is not None and start <= stop < end)
        if count > 0 and groups:
            first = await code_run(str(index.ordered[first_index].code_run_id))
            position = await position_of(first.submitted_message_id)
            if position is not None:
                wake = (
                    wakers[first_index]
                    if wake_boundaries[first_index] == wake_boundaries[last_index]
                    else None
                )
                groups.append(
                    DashboardWorkActivityCodeRun(
                        context_id=first.context_id,
                        message_id=first.submitted_message_id,
                        source_seq=position,
                        recorded_at=first.submitted_at,
                        inference_id=first.inference_id,
                        code_run_id=first.code_run_id,
                        number=first.number,
                        origin=first.origin,
                        inference_wake_message_id=wake,
                        associations=DashboardWorkActivityAssociations(
                            plans=DashboardWorkActivityPlanAssociations(
                                availability=DashboardWorkActivityAssociationAvailability.UNAVAILABLE,
                                references=(),
                            ),
                            results=DashboardWorkActivityResultAssociations(
                                availability=DashboardWorkActivityAssociationAvailability.UNAVAILABLE,
                                references=(),
                            ),
                        ),
                        detail=DashboardWorkActivityCodeRunDetail(
                            context_id=first.context_id,
                            inference_id=first.inference_id,
                            code_run_id=first.code_run_id,
                        ),
                    )
                )
                counts[first.submitted_message_id] = count
        groups.append(fact)
        start = end
    return tuple(groups), counts
