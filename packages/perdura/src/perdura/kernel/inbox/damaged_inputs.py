"""The inputs of a Context whose stored rows do not read.

Such an input is left out wherever the others are asked for, so the Context
goes on without it. What it says is unknown, and so is whose work it belongs
to: it starts nothing. Its lookups are stored beside the row and still say
whether something has it.
"""

from __future__ import annotations

from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.rows import INFERENCE, INPUT, MESSAGE
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import ChannelId, MessageId


def sound_inputs(
    rows: RowReader, lookup: str, value: str = "1"
) -> tuple[InboxEntry, ...]:
    """The inputs with this lookup value that read; `lost_inputs` has the others."""

    return tuple(
        entry
        for _number, entry in rows.readable(INPUT, RowPage(lookup=(lookup, value)))
        if not isinstance(entry, StoredRowInvalid)
    )


def lost_inputs(rows: RowReader) -> tuple[StoredRowInvalid, ...]:
    """Each damaged input that nothing answered, so nothing will."""

    damaged = [
        entry
        for _number, entry in rows.readable(INPUT, RowPage(lookup=("live", "1")))
        if isinstance(entry, StoredRowInvalid)
    ]
    if not damaged:
        return ()
    unanswered = _keys(rows, "unclaimed", "1")
    if any(damage.key not in unanswered for damage in damaged):
        for phase in filter(lambda phase: phase.unanswered, InferencePhase):
            for _number, (ended,) in rows.keys(INFERENCE, "phase", phase.value):
                unanswered |= _keys(rows, "claimed_by", ended)
    return tuple(damage for damage in damaged if damage.key in unanswered)


def _keys(rows: RowReader, lookup: str, value: str) -> set[str]:
    return {key for _number, (key,) in rows.keys(INPUT, lookup, value)}


def lost_inputs_of(
    rows: RowReader, message_ids: tuple[MessageId, ...]
) -> dict[MessageId, StoredRowInvalid]:
    """The damaged input that each of these Messages brought and nothing answered."""

    lost = {damage.key: damage for damage in lost_inputs(rows)}
    return {
        message_id: lost[key]
        for message_id in (message_ids if lost else ())
        for key in _keys(rows, "source", str(message_id)) & lost.keys()
    }


def channel_of_lost_input(
    rows: RowReader, damage: StoredRowInvalid
) -> ChannelId | None:
    """The Channel a damaged input came from, which its lookup still says."""

    number = rows.number(INPUT, damage.key)
    channel_id = None if number is None else rows.found_by(INPUT, number, "channel")
    return None if channel_id is None else ChannelId(channel_id)


def answers_lost_input(rows: RowReader, admission: InferenceAdmission) -> bool:
    """Whether what this Inference answers does not read, so none can go on."""

    try:
        rows.get(INPUT, str(admission.origin.input_message_id))
    except StoredRowInvalid:
        return True
    return False


def is_message_of_this_context(rows: RowReader, damage: StoredRowInvalid) -> bool:
    """Whether the Message a damaged input stands for was posted here.

    A copy of another Context's Message is an input under an id of its own.
    """

    return rows.number(MESSAGE, damage.key) is not None


__all__ = [
    "answers_lost_input",
    "channel_of_lost_input",
    "is_message_of_this_context",
    "lost_inputs",
    "lost_inputs_of",
    "sound_inputs",
]
