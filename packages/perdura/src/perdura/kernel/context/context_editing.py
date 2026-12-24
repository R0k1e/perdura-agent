"""Read the editable context, and apply an Agent's edit of it at settlement.

``me.context`` gives each CodeRun its own copy of four plain lists and the
version it read. When the CodeRun settles, the Runtime compares what the code
left with what it read, by id: a missing id is a deletion, changed text an
edit, an entry without an id a new entry, and list order the order. Three
rules hold on that comparison: a required entry (``context_entry_protection``)
is put back; standing context and work history change only in a Maintenance
inference; and an entry another settlement changed after this code read it
keeps that other change.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.notice.message import Message, MessageMeta, RuntimeMessageSource
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_sections import (
    ENTRY_SOURCE_LIMIT,
    ENTRY_TEXT_CHARS,
    INSTRUCTIONS_KIND,
    NO_EDIT_SOURCES,
    ContextEdit,
    ContextEditEntry,
    ContextEntry,
    ContextEntryRead,
    ContextSections,
    ContextSegment,
    ContextSegmentEdit,
    EditSources,
    MaintenanceRequest,
    StateOverride,
    context_entry_id,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt_mailbox_protection import (
    MailboxRowProtection,
    context_entry_protection,
)
from perdura.kernel.execution.context_state_elements import (
    WORKSPACE_ENTRY_PREFIX,
    StateReading,
    WorkspaceReading,
    current_state_entries,
    overridden,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTEXT_EDITED = parse_message_name("context.edited")
REQUEST_MAINTENANCE = CommandName("context.maintenance.request")
MAINTENANCE_REQUESTED = parse_message_name("context.maintenance_requested")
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
    return ContextEntry(
        id=context_entry_id("instructions", str(context.context_id)),
        kind=INSTRUCTIONS_KIND,
        text=context.instructions or "(no instructions)",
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


def context_view(
    state: ContextState,
    *,
    maintenance_run: RunId | None = None,
    maintenance_inference: OperationId | None = None,
    now: OccurredAt | None = None,
    workspaces: tuple[WorkspaceReading, ...] = (),
) -> ContextView:
    """The lists ``me.context`` holds: staged ones inside Maintenance."""

    sections = state.context_sections
    staged = (
        sections.head.maintenance
        if sections.head.maintenance is not None
        and sections.head.maintenance.matches(
            maintenance_run, inference_id=maintenance_inference
        )
        else None
    )
    facts = current_state_entries(StateReading(state, now=now, workspaces=workspaces))
    shown = overridden(facts, sections.head.state_overrides)
    by_id = {entry.id: entry.digest() for entry in facts}
    return ContextView(
        version=sections.head.version,
        maintenance=staged is not None,
        standing=(
            instructions_entry(state.record),
            *(sections.standing if staged is None else staged.standing),
        ),
        history=sections.history if staged is None else staged.history,
        tail=sections.tail if staged is None else staged.tail,
        state=shown,
        state_facts={entry.id: by_id[entry.id] for entry in shown},
    )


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


def _apply_segment(
    current: tuple[ContextEntry, ...],
    change: ContextSegmentEdit,
    *,
    segment: ContextSegment,
    base_version: int,
    version: int,
    author: str,
    links: EditSources = NO_EDIT_SOURCES,
    notes: list[str],
) -> tuple[ContextEntry, ...]:
    base = {item.id: item.digest for item in change.base}
    by_id = {entry.id: entry for entry in current}
    position = {entry.id: index for index, entry in enumerate(current)}
    listed: list[ContextEntry] = []
    seen: set[str] = set()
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
            listed.append(
                present.model_copy(
                    update={
                        "text": present.text if item.text is None else item.text,
                        "kind": present.kind if item.kind is None else item.kind,
                        "sources": present.sources
                        if item.sources is None
                        else item.sources,
                        "reads": links.reads_for(present.reads, item.sources),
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
        listed.append(
            ContextEntry(
                id=context_entry_id("edit", author, segment.value, str(index)),
                kind=item.kind or _DEFAULT_KIND[segment],
                text=item.text,
                sources=item.sources or (),
                reads=links.reads_for((), item.sources),
                version=version,
            )
        )
    kept: list[ContextEntry] = []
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
    sections: ContextSections,
    change: ContextSegmentEdit,
    *,
    base_version: int,
    version: int,
    notes: list[str],
) -> ContextSections:
    facts = {entry.id: entry for entry in entries}
    overrides = {item.id: item for item in sections.head.state_overrides}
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
    return sections.model_copy(
        update={
            "head": sections.head.model_copy(
                update={
                    "state_overrides": tuple(
                        item
                        for item in overrides.values()
                        if item.id in facts
                        or item.id.startswith(WORKSPACE_ENTRY_PREFIX)
                    )
                }
            )
        }
    )


def apply_context_edit(
    before: ContextSections,
    edit: ContextEdit,
    *,
    instructions: ContextEntry,
    current_state: Callable[[], tuple[ContextEntry, ...]],
    author: str,
    maintenance_run: RunId | None,
    maintenance_inference: OperationId | None = None,
    links: EditSources = NO_EDIT_SOURCES,
) -> tuple[ContextSections, tuple[str, ...]]:
    """The sections after one edit, and what the Agent is told about it.

    `current_state` is read only by an edit of the current state.
    """

    notes: list[str] = []
    sections, version = before.bumped()
    staged = (
        sections.head.maintenance
        if sections.head.maintenance is not None
        and sections.head.maintenance.matches(
            maintenance_run, inference_id=maintenance_inference
        )
        else None
    )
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
        current = (
            sections.segment(segment)
            if staged is None
            else getattr(staged, segment.value)
        )
        updated = _apply_segment(
            current,
            change,
            segment=segment,
            base_version=edit.version,
            version=version,
            author=author,
            links=links,
            notes=notes,
        )
        if staged is None:
            sections = sections.model_copy(update={segment.value: updated})
        else:
            staged = staged.model_copy(update={segment.value: updated})
    if staged is not None:
        sections = sections.model_copy(
            update={"head": sections.head.model_copy(update={"maintenance": staged})}
        )
    if edit.state is not None:
        sections = _apply_state(
            current_state(),
            sections,
            edit.state,
            base_version=edit.version,
            version=version,
            notes=notes,
        )
    return sections, tuple(dict.fromkeys(notes))


def _differs(change: ContextSegmentEdit) -> bool:
    listed = tuple(item.id for item in change.entries)
    return listed != tuple(item.id for item in change.base) or any(
        item.text is not None or item.kind is not None or item.sources is not None
        for item in change.entries
    )


def _reduce_edited(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState) or not isinstance(
        message.data, ContextEdited
    ):
        raise ValueError("A context edit requires Context state")
    sections, _ = apply_context_edit(
        state.context_sections,
        message.data.edit,
        instructions=instructions_entry(state.record),
        current_state=lambda: current_state_entries(
            StateReading(state, now=message.meta.at)
        ),
        author=str(message.data.claim_id),
        maintenance_run=message.data.maintenance_run,
        maintenance_inference=message.data.maintenance_inference,
        links=message.data.sources,
    )
    return state.model_copy(update={"context_sections": sections})


def context_edited_message(
    edited: ContextEdited,
    *,
    message_id: MessageId,
    at: OccurredAt,
    source: RuntimeMessageSource,
) -> Message:
    """The edit fact, committed just before the settlement it belongs to."""

    return Message(
        meta=MessageMeta(
            id=message_id,
            name=CONTEXT_EDITED,
            at=at,
            source=source,
        ),
        data=edited,
    )


class RequestMaintenance(BaseModel):
    """Ask that the Context's next inference run as Maintenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request: MaintenanceRequest
    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource


def _decide_request(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    if not isinstance(data, RequestMaintenance) or not isinstance(state, ContextState):
        raise ValueError("A Maintenance request requires Context state")
    if data.request.request_id != data.message_id:
        raise ContextCommandRefused("A Maintenance request is named by its message")
    return (
        Message(
            meta=MessageMeta(
                id=data.message_id,
                name=MAINTENANCE_REQUESTED,
                at=data.occurred_at,
                source=data.source,
            ),
            data=data.request,
        ),
    )


def _reduce_requested(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState) or not isinstance(
        message.data, MaintenanceRequest
    ):
        raise ValueError("A Maintenance request requires Context state")
    return state.model_copy(
        update={"context_sections": state.context_sections.requested(message.data)}
    )


def context_editing_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=REQUEST_MAINTENANCE,
            actor_scope=ActorScope.CONTEXT,
            input_model=RequestMaintenance,
            fingerprint_projector=default_fingerprint_projector(RequestMaintenance),
            authorizer=lambda data, state: isinstance(data, RequestMaintenance)
            and isinstance(state, ContextState),
            decision=_decide_request,
            emitted_message_names=(MAINTENANCE_REQUESTED,),
        ),
    )


def context_editing_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=CONTEXT_EDITED,
            scope=MessageScope.CONTEXT,
            payload=ContextEdited,
            schema_version=SchemaVersion(1),
            reducer=_reduce_edited,
        ),
        MessageDefinition(
            name=MAINTENANCE_REQUESTED,
            scope=MessageScope.CONTEXT,
            payload=MaintenanceRequest,
            schema_version=SchemaVersion(1),
            reducer=_reduce_requested,
        ),
    )


__all__ = [
    "CONTEXT_EDITED",
    "MAINTENANCE_REQUESTED",
    "OUTSIDE_MAINTENANCE_NOTE",
    "REQUEST_MAINTENANCE",
    "ContextEdit",
    "ContextEditEntry",
    "ContextEdited",
    "ContextEntryRead",
    "ContextSegmentEdit",
    "ContextView",
    "RequestMaintenance",
    "apply_context_edit",
    "context_edited_message",
    "context_editing_command_definitions",
    "context_editing_message_definitions",
    "context_view",
    "instructions_entry",
]
