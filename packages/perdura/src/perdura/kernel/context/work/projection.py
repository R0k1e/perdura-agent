"""What a WorkItem's Handle and the wait for its end read, asked of its rows."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContent,
    TextMessageContent,
)
from perdura.kernel.context.delegation_records import Delegation
from perdura.kernel.context.rows import MESSAGE, RESULT_PUBLICATION, context_of
from perdura.kernel.context.work.publications import ResultPublication
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkResultHead,
)
from perdura.kernel.context.work.result_rows import result_version
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.inbox.claims import find_input, is_opening_input
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.text import clip_cell

_REF_EXCERPT_CHARACTERS = 60


def delegated_handle_data(delegation: Delegation) -> JsonObject:
    """What the delegator's own record states about the receiver's item."""

    return {
        "context_id": str(delegation.receiver_context_id),
        "work_item_id": str(delegation.work_item_id),
        "goal": delegation.task,
        "phase": (
            WorkPhase.ACTIVE.value
            if delegation.outcome is None
            else delegation.outcome.phase.value
        ),
    }


def work_item_handle_data(
    rows: RowReader, item: WorkItemRecord, *, delegated: bool = False
) -> JsonObject:
    """A WorkItem's current fields, citations and latest result.

    A delegator reads the item of another Agent, whose own instructions are not
    the delegator's ``me.context``.
    """

    latest = rows.page(
        RESULT_PUBLICATION,
        RowPage(
            lookup=("work_item", str(item.work_item_id)), limit=1, newest_first=True
        ),
    )
    return {
        "work_item_id": str(item.work_item_id),
        "context_id": str(item.context_id),
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "phase": item.phase.value,
        "progress": item.progress,
        "ref_records": [ref.model_dump(mode="json") for ref in item.refs],
        "ref_displays": [
            _ref_display(rows, ref, delegated=delegated) for ref in item.refs
        ],
        "waiting_for": None
        if item.waiting_for is None
        else item.waiting_for.model_dump(mode="json"),
        "result": _published(rows, latest[0][1].publication)
        if latest
        else _recorded(item.results[-1] if item.results else None),
    }


def work_terminal_data(
    rows: RowReader, item: WorkItemRecord, terminal: WorkTerminal
) -> JsonObject:
    """How the item ended at this exact committed end, reopened since or not."""

    if (terminal.context_id, terminal.work_item_id) != (
        item.context_id,
        item.work_item_id,
    ):
        raise ValueError("Work terminal belongs to another WorkItem")
    return {
        "phase": terminal.phase.value,
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "result": _recorded(terminal.legacy_result)
        if terminal.publication is None
        else _published(rows, terminal.publication),
        "terminal_message_id": str(terminal.terminal_message_id),
        "outcome": terminal.outcome,
        "returned": None
        if terminal.returned is None
        else terminal.returned.model_dump(mode="json"),
        "note": terminal.cancellation_note,
    }


def _published(rows: RowReader, publication: ResultPublication) -> JsonObject:
    delivered = []
    for ref in publication.refs:
        version = result_version(rows, ref.version_id)
        if version is None or version.version.ref != ref:
            raise LookupError(f"Result version is absent: {ref.version_id}")
        delivered.append(version.version.occurred_at)
    return {
        "version": max(ref.version for ref in publication.refs),
        "title": publication.title,
        "files": [ref.name for ref in publication.refs],
        "attachments": [f"result:{ref.version_id}" for ref in publication.refs],
        "at": float(max(delivered)),
    }


def _recorded(head: WorkResultHead | None) -> JsonObject | None:
    """A result recorded before files had versions of their own."""

    return (
        None
        if head is None
        else {
            "version": head.version,
            "title": head.title,
            "files": list(head.files),
            "at": float(head.completed_at),
        }
    )


def _ref_display(rows: RowReader, ref: WorkRef, *, delegated: bool) -> str:
    """One line per citation: its place (when opening) and a short excerpt."""

    context = context_of(rows)
    if ref.message_id == context.opened_message_id or is_opening_input(
        rows, ref.message_id
    ):
        goal = clip_cell(
            " ".join(context.instructions.split()), _REF_EXCERPT_CHARACTERS
        )
        if not delegated:
            return f"ref@me.context {goal or 'context.opened'}"
        return f"ref {goal or 'context.opened'}"
    if (posted := rows.get(MESSAGE, str(ref.message_id))) is not None:
        text = _posted_citation_text(posted.content)
        if text:
            excerpt = clip_cell(" ".join(text.split()), _REF_EXCERPT_CHARACTERS)
            return f"ref {excerpt}".rstrip()
    if (entry := find_input(rows, ref.message_id)) is not None:
        return f"ref {entry.name}"
    if posted is not None:
        return f"ref {ref.message_id}"
    return "ref (not in this Context)"


def _posted_citation_text(content: MessageContent) -> str:
    if isinstance(content, TextMessageContent):
        return content.text
    if isinstance(content, InteractionRequestContent):
        return content.request.title or ""
    return ""


__all__ = ["work_item_handle_data", "work_terminal_data"]
