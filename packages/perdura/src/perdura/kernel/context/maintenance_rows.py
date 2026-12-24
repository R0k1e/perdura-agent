"""When a Context that does nothing is due for Maintenance, asked of its rows."""

from __future__ import annotations

from typing import NamedTuple

from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.context_sections import ContextSegment
from perdura.kernel.context.rows import INFERENCE, SECTION_ENTRY, context_of, latest
from perdura.kernel.context.section_rows import sections_head
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.maintenance_round import idle_maintenance_inference_id
from perdura.primitive.identities import MessageId, OccurredAt


class IdleMaintenance(NamedTuple):
    """The Message an idle Maintenance answers, and when it may start."""

    wake: MessageId
    due_at: OccurredAt


def idle_maintenance(
    rows: RowReader, *, idle_seconds: float, min_tail_chars: int
) -> IdleMaintenance | None:
    """The Maintenance to run once nothing else does, if any is asked for.

    An urgent request starts it at once. Otherwise the Context first rests for
    `idle_seconds`, and without a request its tail holds `min_tail_chars`. One
    that failed is not repeated for the same request or the same rest.
    """

    head = sections_head(rows)
    last = latest(rows, INFERENCE)
    if last is None or head.maintenance is not None:
        return None
    urgent = [request for request in head.requests if request.urgent]
    ended = last.lifecycle
    if urgent:
        due = IdleMaintenance(urgent[-1].request_id, urgent[-1].at)
    elif (
        ended is None
        or ended.phase
        in {InferencePhase.QUEUED, InferencePhase.CANCELLED, InferencePhase.PAUSED}
        or last.maintenance
        or ended.settled_at is None
        or ended.terminal_message_id is None
        or not (head.requests or _tail_holds(rows, min_tail_chars))
    ):
        return None
    else:
        due = IdleMaintenance(
            ended.terminal_message_id, OccurredAt(ended.settled_at + idle_seconds)
        )
    ran = idle_maintenance_inference_id(context_of(rows).context_id, due.wake)
    return None if rows.get(INFERENCE, str(ran)) is not None else due


def _tail_holds(rows: RowReader, chars: int) -> bool:
    tail = rows.where(SECTION_ENTRY, "segment", ContextSegment.TAIL.value)
    return bool(tail) and sum(len(row.entry.text) for row in tail) >= chars


__all__ = ["IdleMaintenance", "idle_maintenance"]
