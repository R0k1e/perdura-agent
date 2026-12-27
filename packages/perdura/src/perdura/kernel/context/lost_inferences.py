"""The Inferences of a Context whose stored rows do not read.

What such an Inference did is told by the rows that name it, never by a copy
of its own. Its lookups are stored beside the row and still say how far it was.
One that had not ended is lost: nothing can end it, so it counts as running no
more, and what it took and did not answer goes to the next Inference.
"""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    INPUT,
    MESSAGE,
    TURN,
    context_of,
)
from perdura.kernel.context.section_rows import sections_head
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import OccurredAt, OperationId


def newest_inference(rows: RowReader) -> InferenceAdmission | StoredRowInvalid | None:
    """The Inference admitted last, or the damage of its row."""

    page = rows.readable(INFERENCE, RowPage(limit=1, newest_first=True))
    return page[0][1] if page else None


def inference_phase(rows: RowReader, inference_id: str) -> InferencePhase | None:
    """How far an Inference is, also when its row is damaged."""

    number = rows.number(INFERENCE, inference_id)
    phase = None if number is None else rows.found_by(INFERENCE, number, "phase")
    return None if phase is None else InferencePhase(phase)


def lost_inferences(rows: RowReader) -> tuple[StoredRowInvalid, ...]:
    """Each Inference that nothing can end or go on with, by its damaged row.

    One a person paused is lost once they resume the Context.
    """

    pages = [RowPage(lookup=INFERENCE.unfinished)]
    if not context_of(rows).paused:
        pages.append(RowPage(lookup=("phase", InferencePhase.PAUSED.value)))
    return tuple(
        row
        for page in pages
        for _number, row in rows.readable(INFERENCE, page)
        if isinstance(row, StoredRowInvalid)
    )


def damaged_inferences(rows: RowReader) -> tuple[StoredRowInvalid, ...]:
    """The damaged rows that change what the Context does now, each once.

    An older one that ended changes nothing: only a list of all shows it.
    """

    recent = (
        *(row for _number, row in rows.readable(INFERENCE, _LAST_TWO)),
        *(
            row
            for _number, row in rows.readable(
                INFERENCE, RowPage(lookup=("phase", InferencePhase.FAILED.value))
            )
        ),
    )
    found = {row.key: row for row in lost_inferences(rows)}
    found |= {row.key: row for row in recent if isinstance(row, StoredRowInvalid)}
    return tuple(found.values())


def held_inputs(rows: RowReader, inference_id: str) -> tuple[InboxEntry, ...]:
    """The inputs an Inference took that nothing has ended."""

    return tuple(
        entry
        for _number, entry in rows.sound(
            INPUT, RowPage(lookup=("claimed_by", inference_id))
        )
        if not entry.ended
        and entry.claimed_by is not None
        and entry.claimed_by.kind is InputClaimKind.INFERENCE
    )


def has_answered(rows: RowReader, inference_id: OperationId) -> bool:
    """Whether a model answered this Inference, so that work of it exists."""

    return bool(
        rows.keys(TURN, "inference", str(inference_id))
        or rows.keys(CODE_RUN_RECORD, "inference", str(inference_id))
    )


def inference_to_release(rows: RowReader) -> OperationId | None:
    """A lost Inference that still holds an input or a Maintenance."""

    staged = sections_head(rows).maintenance
    return next(
        (
            OperationId(lost.key)
            for lost in lost_inferences(rows)
            if held_inputs(rows, lost.key)
            or (staged is not None and str(staged.inference_id) == lost.key)
        ),
        None,
    )


def was_answered(
    rows: RowReader, inference_id: str, entry: InboxEntry | None = None
) -> bool:
    """Whether code of this Inference sent a text where its input came from.

    An input of no conversation, and the opening, are answered by any text.
    """

    own = str(context_endpoint_id(context_of(rows).context_id))
    since = OccurredAt(0) if entry is None else entry.at
    code: set[str] | None = None
    before: int | None = None
    while page := rows.readable(
        MESSAGE,
        RowPage(lookup=("writer", own), before=before, limit=16, newest_first=True),
    ):
        for _number, posted in page:
            if isinstance(posted, StoredRowInvalid):
                continue
            if posted.occurred_at < since:
                return False
            if code is None:
                code = set(code_runs_of(rows, inference_id))
            if (
                posted.code_run_id in code
                and isinstance(posted.content, TextMessageContent)
                and (
                    entry is None
                    or entry.channel_id is None
                    or posted.channel_id == entry.channel_id
                )
            ):
                return True
        before = page[-1][0]
    return False


def has_begun(rows: RowReader) -> bool:
    """Whether an Inference took what the Context was created with.

    A lost one that answered nothing did not: the next one begins again.
    """

    first = rows.readable(INFERENCE, RowPage(limit=1))
    if not first:
        return False
    if not isinstance(first[0][1], StoredRowInvalid):
        return True
    context = context_of(rows)
    opening = {
        key
        for message_id in (context.creation_message_id, context.opened_message_id)
        if message_id is not None
        for key in _keys(rows, "input", str(message_id))
    }
    lost = {row.key for row in lost_inferences(rows)} & opening
    return any(
        not isinstance(row, StoredRowInvalid)
        or row.key not in lost
        or was_answered(rows, row.key)
        for _number, row in rows.readable(INFERENCE, RowPage())
    )


def code_runs_of(rows: RowReader, inference_id: str) -> tuple[str, ...]:
    """The CodeRuns of an Inference, oldest first."""

    return tuple(
        key for _number, (key,) in rows.keys(CODE_RUN_RECORD, "inference", inference_id)
    )


def how_code_ended(rows: RowReader, code_run_id: str) -> str:
    """How a CodeRun of a lost Inference stands, in words the Agent reads."""

    try:
        ended = rows.get(CODE_RUN_SETTLEMENT, code_run_id)
    except StoredRowInvalid:
        return "ended, but how does not read"
    if ended is not None:
        return ended.outcome.value
    return "no recorded end"


def _keys(rows: RowReader, lookup: str, value: str) -> set[str]:
    return {key for _number, (key,) in rows.keys(INFERENCE, lookup, value)}


_LAST_TWO = RowPage(limit=2, newest_first=True)


__all__ = [
    "code_runs_of",
    "damaged_inferences",
    "has_answered",
    "has_begun",
    "held_inputs",
    "how_code_ended",
    "inference_phase",
    "inference_to_release",
    "lost_inferences",
    "newest_inference",
    "was_answered",
]
