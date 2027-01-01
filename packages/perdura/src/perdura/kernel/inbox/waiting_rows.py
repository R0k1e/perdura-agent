"""Which messages wait for the Agent's next Inference, asked of rows."""

from __future__ import annotations

from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.channel_rows import message_row
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunOrigin
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    INFERENCE,
    context_of,
)
from perdura.kernel.inbox.claims import open_to_code
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import EndpointId, MessageId, OccurredAt


def messages_waiting_for_inference(
    rows: RowReader, *, since: OccurredAt
) -> tuple[MessageId, ...]:
    """Messages from someone else posted after `since`, oldest first.

    Each is named by the id it was posted under, the one `me.get` reads. An
    Inference answers the messages pending when it starts, so one posted after
    it waits for the next. Answers to the Agent's own questions are left out:
    the code or call that asked reads them. So are events and deliveries,
    which a running Inference reads in its next request.
    """

    own = context_endpoint_id(context_of(rows).context_id)
    waiting = sorted(sound_inputs(rows, "unclaimed"), key=_position)
    return tuple(
        entry.source_message_id
        for entry in waiting
        if entry.channel_id is not None
        and _from_someone_else(rows, entry, own=own, since=since)
        and open_to_code(rows, entry)
        and not any(
            rows.sound_where(INFERENCE, "input", str(input_id))
            for input_id in (entry.message_id, entry.source_message_id)
        )
    )


def _position(entry: InboxEntry) -> int:
    return int(entry.position)


def _from_someone_else(
    rows: RowReader, entry: InboxEntry, *, own: EndpointId, since: OccurredAt
) -> bool:
    posted = message_row(rows, entry.source_message_id)
    return (
        posted.occurred_at > since
        and posted.sender_endpoint_id != own
        and not isinstance(posted.content, InteractionResponseContent)
    )


def messages_ending_code_window(
    rows: RowReader, code_run_id: CodeRunId
) -> tuple[MessageId, ...]:
    """What ends the window of an Inference that waits for its code.

    What came before the call was in the request the model answered with it.
    Maintenance answers no one, so nothing ends its window early.
    """

    record = rows.get(CODE_RUN_RECORD, str(code_run_id))
    if (
        record is None
        or record.origin is not CodeRunOrigin.INFERENCE
        or record.inference_id is None
    ):
        return ()
    inference = rows.sound_row(INFERENCE, str(record.inference_id))
    if inference is None or inference.maintenance:
        return ()
    return messages_waiting_for_inference(
        rows, since=max(inference.admitted_at, record.submitted_at)
    )


__all__ = ["messages_ending_code_window", "messages_waiting_for_inference"]
