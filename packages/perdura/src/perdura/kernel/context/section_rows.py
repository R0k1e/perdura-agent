"""The editable model context as rows: its head, and one row per entry.

A fact appends one entry to the tail and reads only the last one. Maintenance
keeps the three lists within what a prompt holds, so an edit, a published
revision and a prompt read them whole.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from perdura.abi.notice.message import MessageMeta
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.context_sections import (
    STORED_SEGMENTS,
    CodeEntry,
    ContextEntry,
    ContextSections,
    ContextSectionsHead,
    ContextSegment,
    MaintenanceRequest,
    MessageEntry,
    StagedMaintenance,
    StoredContextEntry,
    Transience,
)
from perdura.kernel.context.context_tail import discard_maintenance
from perdura.kernel.context.maintenance_effect import publish_maintenance
from perdura.kernel.context.rows import SECTION_ENTRY, SECTIONS, ContextTransaction
from perdura.kernel.context.stored_entries import shown_entries, stored_entry
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import MessageId, OperationId


def sections_head(rows: RowReader) -> ContextSectionsHead:
    return rows.get(SECTIONS, "singleton") or ContextSectionsHead(seeded=True)


def read_sections(rows: RowReader) -> ContextSections:
    """The whole snapshot, for an edit, a published revision or a prompt."""

    ordered = sorted(rows.all(SECTION_ENTRY), key=lambda item: item.order)
    shown = shown_entries(rows, [item.entry for item in ordered])
    return ContextSections(
        head=sections_head(rows),
        **{
            segment.value: tuple(
                entry
                for item, entry in zip(ordered, shown, strict=True)
                if item.segment is segment
            )
            for segment in STORED_SEGMENTS
        },
    )


def editable_tail(
    rows: RowReader, sections: ContextSections
) -> tuple[ContextEntry, ...]:
    pending = sections.head.pending
    return sections.tail if pending is None else shown_entries(rows, pending)


def read_tail(rows: RowReader) -> tuple[StoredContextEntry, ...]:
    """The tail as it is stored, for an edit that needs few of its texts.

    Most entries are of the tail, so all are read: that costs less than a lookup.
    """

    tail = (
        item for item in rows.all(SECTION_ENTRY) if item.segment is ContextSegment.TAIL
    )
    return tuple(sorted(tail, key=lambda item: item.order))


def write_sections(
    tx: ContextTransaction, before: ContextSections, after: ContextSections
) -> None:
    """Store what changed between two snapshots."""

    stored = {item.entry.id: item for item in tx.all(SECTION_ENTRY)}
    shown = {
        entry.id: entry
        for segment in STORED_SEGMENTS
        for entry in before.segment(segment)
    }
    placed = [
        # An entry that reads as before is stored as before.
        stored[entry.id].model_copy(update={"segment": segment, "order": order})
        if entry.id in stored and shown.get(entry.id) == entry
        else stored_entry(tx, segment, order, entry)
        for segment in STORED_SEGMENTS
        for order, entry in enumerate(after.segment(segment))
    ]
    _place(tx, stored, placed)
    _put_head(tx, before.head, after.head)


def _put_head(
    tx: ContextTransaction, before: ContextSectionsHead, after: ContextSectionsHead
) -> None:
    if after != before or tx.get(SECTIONS, "singleton") is None:
        tx.put(after)


def _place(
    tx: ContextTransaction,
    stored: Mapping[str, StoredContextEntry],
    placed: Sequence[StoredContextEntry],
) -> None:
    """Make these entries the stored ones of their lists, writing what changed.

    A row's number is the order it was first put in, and appending relies on
    the last tail row being the last entry. So a list keeps the rows up to its
    first moved entry, and every later one is put again.
    """

    kept = {item.entry.id for item in placed}
    tx.delete(*(item for key, item in stored.items() if key not in kept))
    for segment in STORED_SEGMENTS:
        moved = False
        last = -1
        for item in placed:
            if item.segment is not segment:
                continue
            held = stored.get(item.entry.id)
            moved = moved or (
                held is None or held.segment is not segment or held.order <= last
            )
            if held is None or moved:
                tx.delete(held)
                order = last + 1
            else:
                order = held.order
            wanted = item.model_copy(update={"order": order})
            if moved or wanted != held:
                tx.put(wanted)
            last = order


def append_to_tail(
    tx: ContextTransaction, entry: MessageEntry | CodeEntry | ContextEntry
) -> None:
    """Append one fact to the tail at a new version, once per id."""

    if tx.get(SECTION_ENTRY, entry.id) is not None:
        return
    head = sections_head(tx)
    version = head.version + 1
    page = RowPage(
        lookup=("segment", ContextSegment.TAIL.value), limit=1, newest_first=True
    )
    last = next((row.order for _number, row in tx.page(SECTION_ENTRY, page)), -1)
    added = entry.model_copy(update={"version": version})
    pending = None if head.pending is None else (*head.pending, added)
    tx.put(
        head.model_copy(update={"version": version, "pending": pending}),
        StoredContextEntry(
            segment=ContextSegment.TAIL,
            order=last + 1,
            entry=added,
        ),
    )


def request_maintenance(tx: ContextTransaction, request: MaintenanceRequest) -> None:
    """Ask for Maintenance once per request identity."""

    head = sections_head(tx)
    tx.put(ContextSections(head=head).requested(request).head)


def request_for_changed_work(
    tx: ContextTransaction, work_item_id: str, fact: MessageMeta
) -> None:
    """Ask for Maintenance when what it wrote cites a WorkItem that changed."""

    citing = [
        row.entry.id
        for segment in (ContextSegment.STANDING, ContextSegment.HISTORY)
        for row in tx.where(SECTION_ENTRY, "segment", segment.value)
        if isinstance(row.entry, ContextEntry) and work_item_id in row.entry.sources
    ]
    if citing:
        request_maintenance(
            tx,
            MaintenanceRequest(
                request_id=MessageId(f"{fact.id}:source"),
                reason=(
                    f"source changed: WorkItem {work_item_id}, cited by "
                    + ", ".join(citing)
                ),
                at=fact.at,
            ),
        )


def open_maintenance(tx: ContextTransaction, inference_id: OperationId) -> None:
    """Freeze the revision one Maintenance Inference edits."""

    sections = read_sections(tx)
    head = sections.head
    if head.maintenance is not None:
        return
    staged = StagedMaintenance(
        inference_id=inference_id,
        requests=head.requests,
        frozen_version=head.version,
        frozen_tail=tuple(entry.id for entry in sections.tail),
        standing=sections.standing,
        history=sections.history,
        tail=editable_tail(tx, sections),
    )
    tx.put(head.model_copy(update={"maintenance": staged, "requests": ()}))


def close_maintenance(
    tx: ContextTransaction, inference_id: OperationId, phase: InferencePhase
) -> None:
    """Publish the revision of a Maintenance that succeeded, or discard it."""

    staged = sections_head(tx).maintenance
    if staged is None or staged.inference_id != inference_id:
        return
    before = read_sections(tx)
    after = (
        publish_maintenance(before)
        if phase is InferencePhase.SUCCEEDED
        else discard_maintenance(before)
    )
    prefix = after.head.prefix
    if prefix is not None:
        prefix = prefix.model_copy(update={"state": None})
    pending = after.head.pending
    head = after.head.model_copy(
        update={
            "prefix": prefix,
            "pending": None
            if pending is None
            else tuple(e for e in pending if e.transient != Transience.STATE),
            "maintenance_end": after.head.version,
            "blocks": (),
            "half_budget": None,
            "input_limit": None,
        }
    )
    tail = tuple(entry for entry in after.tail if entry.transient != Transience.STATE)
    write_sections(tx, before, after.model_copy(update={"head": head, "tail": tail}))


__all__ = [
    "append_to_tail",
    "close_maintenance",
    "editable_tail",
    "open_maintenance",
    "read_sections",
    "read_tail",
    "request_for_changed_work",
    "request_maintenance",
    "sections_head",
    "write_sections",
]
