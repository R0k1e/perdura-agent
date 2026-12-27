"""Read the editable context, and apply an Agent's edit of it at settlement.

``me.context`` gives each CodeRun its own copy of four plain lists and the
version it read. When the CodeRun settles, the Runtime compares what the code
left with what it read, by id: a missing id is a deletion, changed text an
edit, an entry without an id a new entry, and list order the order. Three
rules hold on that comparison: a required entry (``context_entry_protection``)
is put back; standing context, history and tail edits publish in Maintenance; and an entry another settlement changed after this code read it
keeps that other change.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from perdura.abi.notice.message import RuntimeMessageSource
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.context_sections import (
    ENTRY_SOURCE_LIMIT,
    ENTRY_TEXT_CHARS,
    INSTRUCTIONS_KIND,
    NO_EDIT_SOURCES,
    ContextEdit,
    ContextEntry,
    ContextSectionsHead,
    ContextSegment,
    ContextSegmentEdit,
    EditSources,
    HeldEntry,
    MaintenanceRequest,
    StagedMaintenance,
    StateOverride,
    context_entry_id,
)
from perdura.kernel.context.entry_text import entry_showing
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.execution.agent_prompt_mailbox_protection import (
    MailboxRowProtection,
    context_entry_protection,
)
from perdura.kernel.execution.context_state_elements import (
    WORKSPACE_ENTRY_PREFIX,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from perdura.primitive.text import clip_list, whole_at
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTEXT_EDITED = parse_message_name("context.edited")
REQUEST_MAINTENANCE = CommandName("context.maintenance.request")
MAINTENANCE_REQUESTED = parse_message_name("context.maintenance_requested")
_TAIL_IDS_PER_LINE = 5
_DEFAULT_KIND = {
    ContextSegment.STANDING: "fact",
    ContextSegment.HISTORY: "history",
    ContextSegment.TAIL: "note",
}
OUTSIDE_MAINTENANCE_NOTE = (
    "Standing context and work history change only in Maintenance, so those "
    "edits did not apply. Call await me.maintain(reason) to start one."
)


def instructions_entry(context: ContextMetadata) -> ContextEntry:
    return entry_showing(
        context_entry_id("instructions", str(context.context_id)),
        INSTRUCTIONS_KIND,
        context.instructions or "(no instructions)",
        whole=whole_at("me.instructions"),
    )


class ContextView(BaseModel):
    """The four lists as one reader sees them, at one version."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(ge=0)
    maintenance: bool
    standing: tuple[ContextEntry, ...]
    history: tuple[ContextEntry, ...]
    tail: tuple[ContextEntry, ...]
    state: tuple[ContextEntry, ...]
    # The digest of the Runtime's own text of each shown state entry: a hide
    # or rewrite holds while that fact is unchanged.
    state_facts: dict[str, str] = Field(default_factory=dict)

    def reading(self) -> dict[str, object]:
        """The plain data a CodeRun receives for ``me.context``."""

        def rows(entries: tuple[ContextEntry, ...]) -> list[dict[str, object]]:
            return [
                {
                    "id": entry.id,
                    "kind": entry.kind,
                    "text": entry.text,
                    "sources": list(entry.sources),
                }
                for entry in entries
            ]

        return {
            "version": self.version,
            "maintenance": self.maintenance,
            "standing": rows(self.standing),
            "history": rows(self.history),
            "tail": rows(self.tail),
            "state": rows(self.state),
            "state_facts": dict(self.state_facts),
        }


class ContextEdited(BaseModel):
    """The fact that applies one settled CodeRun's context edit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId
    maintenance_run: RunId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    maintenance_inference: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    edit: ContextEdit
    sources: EditSources = Field(
        default=NO_EDIT_SOURCES, exclude_if=lambda value: value == NO_EDIT_SOURCES
    )

    @model_validator(mode="after")
    def _one_maintenance_owner(self) -> ContextEdited:
        if self.maintenance_run is not None and self.maintenance_inference is not None:
            raise ValueError("A context edit names one Maintenance owner")
        return self


def _segment_edit(
    edit: ContextEdit, segment: ContextSegment
) -> ContextSegmentEdit | None:
    return getattr(edit, segment.value)


def _apply_segment[EntryT: HeldEntry](
    current: tuple[EntryT, ...],
    change: ContextSegmentEdit,
    *,
    shown: Callable[[EntryT], ContextEntry],
    segment: ContextSegment,
    base_version: int,
    version: int,
    author: str,
    links: EditSources = NO_EDIT_SOURCES,
    notes: list[str],
    unshown: frozenset[str],
) -> tuple[EntryT | ContextEntry, ...]:
    """The list after one edit. `shown` gives the text of an entry it rewrites."""

    base = {item.id: item.digest for item in change.base}
    by_id = {entry.id: entry for entry in current}
    position = {entry.id: index for index, entry in enumerate(current)}
    listed: list[EntryT | ContextEntry] = []
    seen: set[str] = set()
    rewritten: list[str] = []
    added: list[str] = []
    for index, item in enumerate(change.entries):
        if item.id is not None and item.id in base and item.id not in seen:
            seen.add(item.id)
            present = by_id.get(item.id)
            changed = (
                item.text is not None
                or item.kind is not None
                or (item.sources is not None)
            )
            if present is None:
                if changed:
                    notes.append(
                        f"{item.id} was removed by other code; your edit of it did not apply."
                    )
                continue
            if not changed:
                listed.append(present)
                continue
            if present.version > base_version:
                notes.append(
                    f"{item.id} was changed by other code after you read it; "
                    "your edit of it did not apply."
                )
                listed.append(present)
                continue
            limit = _over_limit(item.text, item.sources)
            if limit is not None:
                notes.append(f"Your edit of {item.id} did not apply: {limit}")
                listed.append(present)
                continue
            read = shown(present)
            if item.text is not None and item.text != read.text:
                rewritten.append(item.id)
            listed.append(
                read.model_copy(
                    update={
                        "text": read.text if item.text is None else item.text,
                        "kind": read.kind if item.kind is None else item.kind,
                        "sources": read.sources
                        if item.sources is None
                        else item.sources,
                        "reads": links.reads_for(read.reads, item.sources),
                        "version": version,
                    }
                )
            )
            continue
        if item.text is None:
            notes.append(
                f"An entry without text in {segment.value} was skipped; give new "
                "entries their text."
            )
            continue
        limit = _over_limit(item.text, item.sources)
        if limit is not None:
            notes.append(f"A new entry in {segment.value} did not apply: {limit}")
            continue
        entry_id = context_entry_id("edit", author, segment.value, str(index))
        added.append(entry_id)
        listed.append(
            ContextEntry(
                id=entry_id,
                kind=item.kind or _DEFAULT_KIND[segment],
                text=item.text,
                sources=item.sources or (),
                reads=links.reads_for((), item.sources),
                version=version,
            )
        )
    kept: list[EntryT] = []
    removed: list[str] = []
    staying: list[str] = []
    for entry_id in base:
        if entry_id in seen or entry_id not in by_id:
            continue
        present = by_id[entry_id]
        if present.version > base_version:
            notes.append(
                f"{entry_id} was changed by other code after you read it, so it "
                "was not removed."
            )
            kept.append(present)
        elif entry_id in unshown:
            kept.append(present)
            staying.append(entry_id)
        else:
            removed.append(entry_id)
    if segment is ContextSegment.TAIL:
        if removed:
            notes.append(f"Tail removed: {clip_list(removed, _TAIL_IDS_PER_LINE)}")
        if staying:
            notes.append(
                f"Tail staying: {clip_list(staying, _TAIL_IDS_PER_LINE)}. "
                "These entries stay because no page showed them. "
                "They come with a later Maintenance."
            )
        if rewritten:
            notes.append(f"Tail rewritten: {clip_list(rewritten, _TAIL_IDS_PER_LINE)}")
        if added:
            notes.append(f"Tail added: {clip_list(added, _TAIL_IDS_PER_LINE)}")
    # Entries this code never read -- appended since -- keep their place at
    # the end, in order.
    later = [entry for entry in current if entry.id not in base]
    final = [*listed]
    for entry in kept:
        at = next(
            (
                index
                for index, other in enumerate(final)
                if position.get(other.id, -1) > position[entry.id]
            ),
            len(final),
        )
        final.insert(at, entry)
    return (*final, *later)


def _over_limit(text: str | None, sources: tuple[str, ...] | None) -> str | None:
    """Why an entry's text or sources exceed what an entry holds, if they do.

    The edit is refused for that entry alone, so the rest of the code's
    edits still apply and the CodeRun settles as its code ended.
    """

    if sources is not None and len(sources) > ENTRY_SOURCE_LIMIT:
        return (
            f"it cites {len(sources)} sources and an entry holds at most "
            f"{ENTRY_SOURCE_LIMIT}; cite fewer."
        )
    if text is not None and len(text) > ENTRY_TEXT_CHARS:
        return (
            f"its text has {len(text)} characters and an entry holds at most "
            f"{ENTRY_TEXT_CHARS}; shorten it."
        )
    return None


def _strip_instructions(
    change: ContextSegmentEdit, head: ContextEntry, notes: list[str]
) -> ContextSegmentEdit:
    """Take the read-only instructions out of a standing edit, noting a change."""

    if any(item.id == head.id for item in change.base):
        listed = [item for item in change.entries if item.id == head.id]
        if not listed or any(item.text is not None for item in listed):
            notes.append(
                f"Restored {head.id}: the instructions always lead the standing "
                "context, and only their creator revises them."
            )
    return ContextSegmentEdit(
        base=tuple(item for item in change.base if item.id != head.id),
        entries=tuple(item for item in change.entries if item.id != head.id),
    )


def _apply_state(
    entries: tuple[ContextEntry, ...],
    head: ContextSectionsHead,
    change: ContextSegmentEdit,
    *,
    base_version: int,
    version: int,
    notes: list[str],
) -> ContextSectionsHead:
    facts = {entry.id: entry for entry in entries}
    overrides = {item.id: item for item in head.state_overrides}
    listed = {item.id: item for item in change.entries if item.id is not None}
    if any(
        item.id is None or item.id not in {b.id for b in change.base}
        for item in change.entries
    ):
        notes.append(
            "Current state lists live facts, so new state entries did not apply; "
            "write notes into the tail instead."
        )
    for read in change.base:
        item = listed.get(read.id)
        if item is not None and item.text is None:
            continue
        fact = facts.get(read.id)
        if fact is None and not read.id.startswith(WORKSPACE_ENTRY_PREFIX):
            continue
        # A Workspace row comes from that Workspace's snapshot, which this
        # state does not hold: the override carries the digest the code read,
        # and shows only while the live row still has it.
        if (
            fact is not None
            and context_entry_protection(fact.kind) is MailboxRowProtection.CONTROL
        ):
            notes.append(f"Restored {read.id}: a {fact.kind} entry always shows.")
            continue
        if fact is not None and fact.digest() != read.digest:
            notes.append(
                f"{read.id} changed after you read it, so your edit of it did not apply."
            )
            continue
        if item is not None and item.text is not None:
            limit = _over_limit(item.text, None)
            if limit is not None:
                notes.append(f"Your edit of {read.id} did not apply: {limit}")
                continue
        existing = overrides.get(read.id)
        if existing is not None and existing.version > base_version:
            notes.append(
                f"{read.id} was edited by other code after you read it; "
                "your edit of it did not apply."
            )
            continue
        overrides[read.id] = StateOverride(
            id=read.id,
            digest=read.digest,
            text=None if item is None else item.text,
            version=version,
        )
    return head.model_copy(
        update={
            "state_overrides": tuple(
                item
                for item in overrides.values()
                if item.id in facts or item.id.startswith(WORKSPACE_ENTRY_PREFIX)
            )
        }
    )


class EditedContext(NamedTuple):
    """The new section head and the settlement notes."""

    head: ContextSectionsHead
    notes: tuple[str, ...]


def staged_revision(
    head: ContextSectionsHead,
    *,
    run_id: RunId | None = None,
    inference_id: OperationId | None = None,
) -> StagedMaintenance | None:
    """The revision this Maintenance edits instead of the live lists."""

    staged = head.maintenance
    if staged is None or not staged.matches(run_id, inference_id=inference_id):
        return None
    return staged


def apply_context_edit(
    head: ContextSectionsHead,
    tail: tuple[HeldEntry, ...],
    edit: ContextEdit,
    *,
    shown: Callable[[HeldEntry], ContextEntry],
    instructions: ContextEntry,
    current_state: Callable[[], tuple[ContextEntry, ...]],
    author: str,
    maintenance_run: RunId | None,
    maintenance_inference: OperationId | None = None,
    links: EditSources = NO_EDIT_SOURCES,
) -> EditedContext:
    """The head and the tail after one edit, and what the Agent is told about it.

    `shown` is asked only for an entry the edit rewrites, and `current_state`
    only by an edit of the current state.
    """

    notes: list[str] = []
    version = head.version + 1
    head = head.model_copy(update={"version": version})
    staged = staged_revision(
        head, run_id=maintenance_run, inference_id=maintenance_inference
    )
    pending = head.pending if head.pending is not None else tail
    for segment in (
        ContextSegment.STANDING,
        ContextSegment.HISTORY,
        ContextSegment.TAIL,
    ):
        change = _segment_edit(edit, segment)
        if change is None:
            continue
        if segment is ContextSegment.STANDING:
            change = _strip_instructions(change, instructions, notes)
        if segment is not ContextSegment.TAIL and staged is None:
            if _differs(change):
                notes.append(OUTSIDE_MAINTENANCE_NOTE)
            continue
        updated = _apply_segment(
            pending if staged is None else getattr(staged, segment.value),
            change,
            shown=shown,
            segment=segment,
            base_version=edit.version,
            version=version,
            author=author,
            links=links,
            notes=notes,
            unshown=frozenset(staged.unshown)
            if staged is not None and segment is ContextSegment.TAIL
            else frozenset(),
        )
        if staged is None:
            if updated != pending:
                head = head.model_copy(update={"pending": updated})
                notes.append(
                    "Your tail edits take effect when the next Maintenance publishes."
                )
        else:
            staged = staged.model_copy(update={segment.value: updated})
    if staged is not None:
        head = head.model_copy(update={"maintenance": staged})
    if edit.state is not None:
        head = _apply_state(
            current_state(),
            head,
            edit.state,
            base_version=edit.version,
            version=version,
            notes=notes,
        )
    return EditedContext(head, tuple(dict.fromkeys(notes)))


def _differs(change: ContextSegmentEdit) -> bool:
    listed = tuple(item.id for item in change.entries)
    return listed != tuple(item.id for item in change.base) or any(
        item.text is not None or item.kind is not None or item.sources is not None
        for item in change.entries
    )


class RequestMaintenance(BaseModel):
    """Ask that the Context's next inference run as Maintenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request: MaintenanceRequest
    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource


__all__ = [
    "CONTEXT_EDITED",
    "MAINTENANCE_REQUESTED",
    "OUTSIDE_MAINTENANCE_NOTE",
    "REQUEST_MAINTENANCE",
    "ContextEdited",
    "ContextView",
    "EditedContext",
    "RequestMaintenance",
    "apply_context_edit",
    "instructions_entry",
    "staged_revision",
]
