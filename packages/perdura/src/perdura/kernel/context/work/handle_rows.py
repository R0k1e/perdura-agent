"""What a WorkItem's Handle and a wait for its end read, from the rows.

Each read asks for one item: its row, its last publication and the Messages it
cites. The end of delegated work is read here too, because the delegator's
wait returns the input that carried it.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.json import JsonObject
from perdura.kernel.context.delegation import DELEGATION_SETTLED, DelegationSettled
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
    DelegationRecord,
)
from perdura.kernel.context.rows import (
    INPUT,
    MESSAGE,
    OPERATION,
    RESULT_PUBLICATION,
    RESULT_VERSION,
    context_of,
)
from perdura.kernel.context.work.item_rows import require_item
from perdura.kernel.context.work.publications import ResultPublication, delivery_id
from perdura.kernel.context.work.records import WorkRef, WorkResultHead
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.inbox.claims import find_input, is_opening_input
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import OccurredAt, OperationId, WorkItemId
from perdura.primitive.text import clip_cell

REF_EXCERPT_CHARACTERS = 60
_TEXT_FIELDS = ("text", "content", "body", "summary", "goal", "path", "filename")


def work_handle_data(rows: RowReader, work_item_id: WorkItemId) -> JsonObject:
    """A WorkItem as its Handle shows it, with the last result it delivered."""

    item = require_item(rows, work_item_id)
    page = RowPage(lookup=("work_item", str(work_item_id)), limit=1, newest_first=True)
    delivered = [row.publication for _, row in rows.page(RESULT_PUBLICATION, page)]
    if delivered:
        result = _publication_data(rows, work_item_id, delivered[0])
    else:
        result = _head_data(item.results[-1]) if item.results else None
    return {
        "work_item_id": str(item.work_item_id),
        "context_id": str(item.context_id),
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "phase": item.phase.value,
        "ref_records": [ref.model_dump(mode="json") for ref in item.refs],
        "ref_displays": [_ref_display(rows, ref) for ref in item.refs],
        "waiting_for": None
        if item.waiting_for is None
        else item.waiting_for.model_dump(mode="json"),
        "progress": item.progress,
        "result": result,
    }


def work_terminal_data(rows: RowReader, terminal: WorkTerminal) -> JsonObject:
    """How one end of a WorkItem reads: its phase, and the result of that end."""

    item = require_item(rows, terminal.work_item_id)
    if terminal.context_id != item.context_id:
        raise ValueError("Work terminal belongs to another Context")
    if terminal.publication is not None:
        result = _publication_data(rows, item.work_item_id, terminal.publication)
    elif terminal.legacy_result is not None:
        result = _head_data(terminal.legacy_result)
    else:
        result = None
    return {
        "phase": terminal.phase.value,
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "result": result,
        "terminal_message_id": str(terminal.terminal_message_id),
    }


def delegation_end(
    rows: RowReader, delegation: DelegationRecord, operation_id: OperationId
) -> tuple[DelegationOutcome | None, JsonObject]:
    """How delegated work ended for this wait, and the input that said so.

    A reopened item can end twice. The end this wait claimed is its answer,
    whatever ended later; without a claim it is the last recorded end. The
    input of that end is named too when another open wait holds it, so that the
    first call to return it consumes it.
    """

    held: JsonObject = {}
    for entry in rows.where(INPUT, "live", "1"):
        claim = entry.claimed_by
        if (
            claim is None
            or claim.kind is not InputClaimKind.CODE
            or entry.name != DELEGATION_SETTLED
        ):
            continue
        settled = DelegationSettled.model_validate(entry.body)
        if settled.delegation_id != delegation.delegation_id:
            continue
        source: JsonObject = {"claimed_input": str(entry.source_message_id)}
        if claim.consumer_id == str(operation_id):
            return settled.outcome, source
        holder = rows.get(OPERATION, claim.consumer_id)
        if (
            settled.outcome == delegation.outcome
            and holder is not None
            and holder.phase is not OperationPhase.SETTLED
        ):
            held = source
    return delegation.outcome, held


def _publication_data(
    rows: RowReader, work_item_id: WorkItemId, publication: ResultPublication
) -> JsonObject:
    refs = publication.refs
    return {
        "version": max(ref.version for ref in refs),
        "title": publication.title,
        "files": [ref.name for ref in refs],
        "attachments": [delivery_id(ref.version_id) for ref in refs],
        "at": float(
            max(_delivered_at(rows, work_item_id, str(ref.version_id)) for ref in refs)
        ),
    }


def _delivered_at(
    rows: RowReader, work_item_id: WorkItemId, version_id: str
) -> OccurredAt:
    # A released goal result can carry a file no WorkItem delivered.
    for owner in (work_item_id, None):
        stored = rows.get(RESULT_VERSION, str(owner), version_id)
        if stored is not None:
            return stored.version.occurred_at
    raise LookupError(f"Result version is absent: {version_id}")


def _head_data(head: WorkResultHead) -> JsonObject:
    return {
        "version": head.version,
        "title": head.title,
        "files": list(head.files),
        "at": float(head.completed_at),
    }


def _ref_display(rows: RowReader, ref: WorkRef) -> str:
    """One cited Message by its first words."""

    if is_opening_input(rows, ref.message_id):
        text = context_of(rows).instructions
    elif (posted := rows.get(MESSAGE, str(ref.message_id))) is not None:
        text = _first_text(posted.content.model_dump(mode="json"))
    elif (entry := find_input(rows, ref.message_id)) is not None:
        text = _first_text(entry.body) or str(entry.name)
    else:
        return "ref (not in this Context)"
    return f"ref {clip_cell(' '.join(text.split()), REF_EXCERPT_CHARACTERS)}".rstrip()


def _first_text(data: object) -> str:
    if isinstance(data, str):
        return data
    if not isinstance(data, Mapping):
        return ""
    for field in _TEXT_FIELDS:
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            return value
    for value in data.values():
        nested = _first_text(value) if isinstance(value, Mapping) else ""
        if nested:
            return nested
    return ""


__all__ = ["delegation_end", "work_handle_data", "work_terminal_data"]
