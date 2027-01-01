"""The ends of a WorkItem, asked of their rows."""

from __future__ import annotations

from perdura.kernel.context.rows import WORK_TERMINAL
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import LogPosition, MessageId, WorkItemId


def read_end(
    rows: RowReader, work_item_id: WorkItemId, terminal_message_id: MessageId
) -> WorkTerminal | None:
    """The end this fact recorded, which must be one of this item."""

    end = rows.get(WORK_TERMINAL, str(terminal_message_id))
    if end is not None and end.work_item_id != work_item_id:
        raise ValueError("Work terminal belongs to another WorkItem")
    return end


def ends_of(rows: RowReader, work_item_id: WorkItemId) -> tuple[WorkTerminal, ...]:
    """Every time the item ended, the first first."""

    return rows.where(WORK_TERMINAL, "work_item", str(work_item_id))


def next_end(
    rows: RowReader, work_item_id: WorkItemId, *, after: LogPosition
) -> WorkTerminal | None:
    """The first end the log holds after this position."""

    return next(
        (end for end in ends_of(rows, work_item_id) if end.position > after), None
    )


def last_end(rows: RowReader, work_item_id: WorkItemId) -> WorkTerminal | None:
    """How the item ended last, also when it was taken up again since."""

    page = RowPage(lookup=("work_item", str(work_item_id)), limit=1, newest_first=True)
    return next((end for _number, end in rows.page(WORK_TERMINAL, page)), None)


def current_end(rows: RowReader, item: WorkItemRecord) -> WorkTerminal | None:
    """How the item ended, or None while it is open."""

    return last_end(rows, item.work_item_id) if item.phase.is_terminal else None


__all__ = ["current_end", "ends_of", "last_end", "next_end", "read_end"]
