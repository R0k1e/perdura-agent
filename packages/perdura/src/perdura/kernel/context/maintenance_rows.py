"""When a Context that does nothing is due for Maintenance, asked of its rows."""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    InferenceContextFull,
    InferencePhase,
)
from perdura.kernel.context.context_sections import (
    ContextSectionsHead,
    StoredContextEntry,
)
from perdura.kernel.context.context_tail import MESSAGE_KIND, fact_entry_id
from perdura.kernel.context.inference_commands import replied_to
from perdura.kernel.context.maintenance_effect import retained_steps
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.rows import (
    INFERENCE,
    MESSAGE,
    active_inference,
    context_of,
    last_inference,
)
from perdura.kernel.context.section_rows import read_tail, sections_head
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.models import InboxEntry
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
    that failed is not repeated for the same request or the same rest. What
    a released build left counts once an Inference of this build has read it.
    """

    head = sections_head(rows)
    last = last_inference(rows)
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
        or not (
            head.requests
            or (last.origin.run_id is None and _tail_holds(rows, min_tail_chars))
        )
    ):
        return None
    else:
        due = IdleMaintenance(
            ended.terminal_message_id, OccurredAt(ended.settled_at + idle_seconds)
        )
    ran = idle_maintenance_inference_id(context_of(rows).context_id, due.wake)
    return None if rows.number(INFERENCE, str(ran)) is not None else due


def maintenance_to_start(
    rows: RowReader, *, idle_seconds: float, min_tail_chars: int
) -> IdleMaintenance | None:
    """The Maintenance to run now or later, None while something else runs.

    Code still running delays it, unless the work of an Inference that ran
    full waits for this Maintenance.
    """

    context = context_of(rows)
    if (
        context.lifecycle is not ContextLifecycle.OPEN
        or context.paused
        or active_inference(rows) is not None
        or (has_open_code(rows) and not work_waits(rows))
    ):
        return None
    return idle_maintenance(
        rows, idle_seconds=idle_seconds, min_tail_chars=min_tail_chars
    )


def work_waits(rows: RowReader) -> bool:
    """Whether the work of a full Inference goes on only after its Maintenance."""

    return any(work_waits_for(rows, entry) for entry in sound_inputs(rows, "unclaimed"))


def work_waits_for(rows: RowReader, entry: InboxEntry) -> bool:
    """Whether this input hands on work whose Maintenance has not ended.

    Maintenance answers the request that Inference made or, failing, drops it;
    the work goes on either way.
    """

    return entry.name == INFERENCE_CONTEXT_FULL and (
        InferenceContextFull.model_validate(entry.body).maintenance_request_id
        in {request.request_id for request in sections_head(rows).requests}
    )


def retirement(
    rows: RowReader, head: ContextSectionsHead
) -> tuple[tuple[int, ...], tuple[StoredContextEntry, ...]]:
    """The steps to retain and the entries due to leave at publication."""

    tail = read_tail(rows)
    keep = retained_steps(head, tail)
    candidates = tuple(
        row
        for row in tail
        if row.entry.transient or not keep or row.entry.version < keep[0]
    )
    if not candidates:
        return keep, ()
    person = dashboard_endpoint_id(context_of(rows).context_id)
    unanswered = {
        fact_entry_id(MESSAGE_KIND, str(posted.message_id))
        for posted in rows.all(MESSAGE)
        if posted.sender_endpoint_id == person
        and not replied_to(rows, posted.message_id)
    }
    return keep, tuple(row for row in candidates if row.entry.id not in unanswered)


def _tail_holds(rows: RowReader, chars: int) -> bool:
    _, leaving = retirement(rows, sections_head(rows))
    return bool(leaving) and sum(row.chars for row in leaving) >= chars


__all__ = [
    "IdleMaintenance",
    "idle_maintenance",
    "maintenance_to_start",
    "retirement",
    "work_waits",
    "work_waits_for",
]
