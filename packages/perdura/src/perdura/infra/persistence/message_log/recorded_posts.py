"""Raw history says what a Message says, beside the record that only names it."""

from __future__ import annotations

from typing import Final

from perdura.abi.notice.message_history import MessageHistoryRecord, RecordedPost
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader

# Version 1 of both facts repeats the Message in the record itself.
_REPEATED_IN_THE_RECORD: Final = 1


def with_recorded_post(
    rows: RowReader, record: MessageHistoryRecord
) -> MessageHistoryRecord:
    """The record as stored, and the Message it names. It reads at most one row."""

    message_id = _named_message(record)
    if message_id is None:
        return record
    return record.model_copy(update={"posted": _recorded_post(rows, message_id)})


def _named_message(record: MessageHistoryRecord) -> str | None:
    if record.schema_version == _REPEATED_IN_THE_RECORD:
        return None
    if record.message_name == MESSAGE_POSTED:
        return str(record.message_id)
    if record.message_name == CONTEXT_MESSAGE_RECEIVED and isinstance(
        record.data, dict
    ):
        return str(record.data.get("source_message_id"))
    return None


def _recorded_post(rows: RowReader, message_id: str) -> RecordedPost:
    try:
        message = rows.get(MESSAGE, message_id)
    except StoredRowInvalid as error:
        return RecordedPost(unreadable=str(error))
    if message is None:
        return RecordedPost(
            unreadable=f"The store holds no Message row; message_id={message_id!r}"
        )
    return RecordedPost(message=message.model_dump(mode="json"))


__all__ = ["with_recorded_post"]
