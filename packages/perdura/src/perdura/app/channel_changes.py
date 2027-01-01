"""Which Messages of a Channel one logged fact posted or changed.

A Channel shows beside a Message the thread it began and the Inferences it
reached, so a fact about an Inference, a call or a CodeRun changes Messages too.
The fact only says which ones; what they show is read from their rows.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.communication.channel_reads import thread_root
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.code_run_definitions import CodeRunSubmitted, InferenceEnded
from perdura.kernel.context.code_run_state import (
    CodeRunSettled,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceContextFull,
)
from perdura.kernel.context.conversation_projection import awaited_message_id
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.inference_admission import (
    InferenceAdmitted,
    InferenceTerminated,
)
from perdura.kernel.context.routing import InputRouted
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
)
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.inbox.claims import sound_input
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.syscall.messages import (
    SYSCALL_SUCCEEDED,
    SyscallEnded,
    SyscallRequested,
)
from perdura.primitive.identities import ChannelId, MessageId


def changed_messages(
    rows: RowReader, channel_id: ChannelId, fact: Message
) -> tuple[PostedCommunicationMessage, ...]:
    """The Messages of the Channel to show again; a posted one comes first."""

    if fact.meta.name == MESSAGE_POSTED:
        posted = rows.get(MESSAGE, str(fact.meta.id))
        if posted is None or posted.channel_id != channel_id:
            return ()
        if posted.reply_to is None:
            return (posted,)
        return (posted, thread_root(rows, posted))
    numbered = {
        number: message
        for identity in _touched(rows, fact)
        if (message := rows.get(MESSAGE, str(identity))) is not None
        and message.channel_id == channel_id
        and (number := rows.number(MESSAGE, str(identity))) is not None
    }
    return tuple(numbered[number] for number in sorted(numbered))


def _touched(rows: RowReader, fact: Message) -> set[MessageId]:
    """The Messages whose Inference or other consumer this fact changed."""

    payload = fact.data
    if isinstance(payload, InferenceAdmitted):
        return _taken_by(rows, payload.admission)
    if isinstance(payload, InferenceTerminated):
        ended = rows.sound_row(INFERENCE, str(payload.inference_id))
        return set() if ended is None else _taken_by(rows, ended)
    if isinstance(payload, CodeRunSubmitted):
        payload = rows.get(CODE_RUN, str(payload.code_run_id))
    if isinstance(payload, (CodeRunSubmission, InferenceEnded, InferenceContextFull)):
        # Each can end an Inference, which settles the input it answers.
        if payload.inference_origin is None:
            return set()
        answered = payload.inference_origin.input_message_id
        return _sources(rows, (answered, *_answers_left_by_code(rows, answered)))
    if isinstance(payload, CodeRunSettled):
        return _sources(rows, settlement_of(rows, payload).unread_answers)
    if isinstance(payload, EventFired):
        return set() if payload.claimed_input is None else {payload.claimed_input}
    if isinstance(payload, InputRouted):
        return {payload.input_message_id}
    if isinstance(payload, SyscallRequested) or (
        isinstance(payload, SyscallEnded) and fact.meta.name == SYSCALL_SUCCEEDED
    ):
        return {
            entry.source_message_id
            for entry in sound_inputs(rows, "claimed_by", str(payload.operation_id))
        }
    if isinstance(payload, SyscallEnded):
        # A wait that ended without its answer gives back what it took.
        call = rows.get(OPERATION, str(payload.operation_id))
        awaited = None if call is None else awaited_message_id(call)
        return (
            set()
            if awaited is None
            else {
                reply.message_id
                for reply in rows.where(MESSAGE, "reply_to", awaited)
                if rows.number(INPUT, str(reply.message_id)) is not None
            }
        )
    return set()


def _taken_by(rows: RowReader, admission: InferenceAdmission) -> set[MessageId]:
    origin = admission.communication_origin
    taken = _sources(
        rows, (admission.origin.input_message_id, *admission.additional_input_ids)
    )
    return taken if origin is None else taken | {origin.message_id}


def _sources(rows: RowReader, inputs: Iterable[MessageId]) -> set[MessageId]:
    """The Messages these inputs brought, by their own id and the sender's."""

    found: set[MessageId] = set()
    for identity in inputs:
        entry = sound_input(rows, identity)
        found |= {identity} if entry is None else {identity, entry.source_message_id}
    return found


def _answers_left_by_code(
    rows: RowReader, input_id: MessageId
) -> tuple[MessageId, ...]:
    """The answers that ended code left, when this input is its settlement."""

    return tuple(
        answer
        for record in rows.where(CODE_RUN_RECORD, "settled", str(input_id))
        if (kept := rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))) is not None
        for answer in kept.unread_answers
    )


__all__ = ["changed_messages"]
