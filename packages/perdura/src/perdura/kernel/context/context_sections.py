"""The stored snapshot of one Context's editable model context.

The prompt has five sections. The system section belongs to the Runtime and is
not stored here. Standing context and work history are lists the Agent writes
in Maintenance; the tail is the list of raw facts since the last Maintenance,
appended when each fact commits; current state is derived from the Context's
other snapshots at read time, and only the Agent's hide or replace overrides of
its entries are stored. Every entry carries the snapshot version at which its
text was last set, which is what a later edit is checked against.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Self
from weakref import WeakValueDictionary

from perdura.abi.execution.source_version import SourceRead, bounded_reads, latest_reads
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import MessageId, OccurredAt, OperationId, RunId
from perdura.primitive.identity_span import identical_prefix_length
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest
from pydantic import BaseModel, ConfigDict, Field, model_validator

# The kind of the standing context's read-only head: the Context's
# instructions, which only the creator revises.
INSTRUCTIONS_KIND = "instructions"
ENTRY_TEXT_CHARS = 200_000
ENTRY_KIND_CHARS = 64
ENTRY_SOURCE_LIMIT = 64
ENTRY_READ_LIMIT = 256
# The newest requests a Context keeps while no Maintenance has claimed them.
MAINTENANCE_REQUEST_LIMIT = 16
MAINTENANCE_REASON_CHARS = 500
# A request whose reason starts so asks because the context exceeds its budget.
BUDGET_REASON_PREFIX = "context budget"
_EDIT_LIMIT = 10_000


class ContextSegment(StrEnum):
    """The four sections the Agent edits, in prompt order."""

    STANDING = "standing"
    HISTORY = "history"
    TAIL = "tail"
    STATE = "state"


STORED_SEGMENTS = (ContextSegment.STANDING, ContextSegment.HISTORY, ContextSegment.TAIL)


def context_entry_id(*parts: str) -> str:
    """The short id of the entry one intent names, such as ``e_3k9xqa7m2pdt``."""

    return short_id_from_digest(
        ObjectKind.CONTEXT_ENTRY, sha256_hex("context-entry\x00" + "\x00".join(parts))
    )


class ContextEntry(BaseModel):
    """One entry of a section, as the prompt and ``me.context`` show it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    kind: str = Field(min_length=1, max_length=ENTRY_KIND_CHARS)
    text: str = Field(max_length=ENTRY_TEXT_CHARS)
    sources: tuple[str, ...] = Field(default=(), max_length=ENTRY_SOURCE_LIMIT)
    # The external sources the text rests on, each with the version it was
    # written from. A rewrite keeps them.
    reads: tuple[SourceRead, ...] = Field(
        default=(), max_length=ENTRY_READ_LIMIT, exclude_if=lambda value: not value
    )
    # The snapshot version at which this text was set.
    version: int = Field(default=0, ge=0)

    def digest(self) -> str:
        """What a reader compares to tell whether this entry changed."""

        return entry_digest(self.kind, self.text, self.sources)


def entry_digest(kind: str, text: str, sources: tuple[str, ...]) -> str:
    return sha256_hex("\x00".join((kind, text, *sources)))


class StoredContextEntry(BaseModel):
    """One stored entry of the standing, history or tail list, in its place."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    segment: ContextSegment
    order: int = Field(ge=0)
    entry: ContextEntry


class StateOverride(BaseModel):
    """The Agent hid or rewrote one current-state entry.

    It holds while the entry's own text still has ``digest``; once the fact
    behind it changes, the entry shows again as the Runtime renders it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=256)
    digest: str = Field(min_length=64, max_length=64)
    # None hides the entry.
    text: str | None = Field(default=None, max_length=ENTRY_TEXT_CHARS)
    version: int = Field(ge=0)


class MaintenanceRequest(BaseModel):
    """One reason the next inference should run as Maintenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: MessageId
    reason: str = Field(min_length=1, max_length=MAINTENANCE_REASON_CHARS)
    at: OccurredAt
    # The Agent's own request and budget pressure start Maintenance as soon
    # as the Context is free; a milestone or source change waits for idle.
    urgent: bool = Field(default=False, exclude_if=lambda value: not value)


class StagedMaintenance(BaseModel):
    """The revision one Maintenance inference edits, published when it ends.

    It freezes the version and the tail it started from. Its code edits these
    staged lists; entries appended to the live tail after the freeze are not
    part of it and stay in the tail when it publishes.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    inference_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    requests: tuple[MaintenanceRequest, ...] = ()
    frozen_version: int = Field(ge=0)
    frozen_tail: tuple[str, ...] = ()
    standing: tuple[ContextEntry, ...] = ()
    history: tuple[ContextEntry, ...] = ()
    tail: tuple[ContextEntry, ...] = ()

    @model_validator(mode="after")
    def _one_owner(self) -> Self:
        if (self.run_id is None) == (self.inference_id is None):
            raise ValueError("Maintenance requires one execution identity")
        return self

    def matches(
        self, run_id: RunId | None = None, *, inference_id: OperationId | None = None
    ) -> bool:
        if self.inference_id is not None:
            return self.inference_id == inference_id
        return self.run_id is not None and self.run_id == run_id


class ContextSectionsHead(BaseModel):
    """Everything about the sections that is not one of their entries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(default=0, ge=0)
    # Whether the sections were seeded from what this Context held before
    # they existed; a Context created since is seeded empty at its first fact.
    seeded: bool = False
    # The Steps before this number are in the sections, as entries or in a
    # summary; a Context that never ran one stays at 0.
    carried_steps: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    # The version the latest Maintenance published, 0 before any.
    published_version: int = Field(default=0, ge=0)
    # The published version a budget request was last made for: a context
    # still over budget after one Maintenance asks once more, not every turn.
    budget_requested_for: int | None = Field(default=None, ge=0)
    state_overrides: tuple[StateOverride, ...] = ()
    requests: tuple[MaintenanceRequest, ...] = ()
    maintenance: StagedMaintenance | None = None


class ContextSections(BaseModel):
    """The standing, history and tail lists and their head."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    head: ContextSectionsHead = ContextSectionsHead()
    standing: tuple[ContextEntry, ...] = ()
    history: tuple[ContextEntry, ...] = ()
    tail: tuple[ContextEntry, ...] = ()

    def segment(self, segment: ContextSegment) -> tuple[ContextEntry, ...]:
        if segment is ContextSegment.STANDING:
            return self.standing
        if segment is ContextSegment.HISTORY:
            return self.history
        if segment is ContextSegment.TAIL:
            return self.tail
        raise ValueError("Current state is derived, not stored")

    def stored_entries(self) -> tuple[StoredContextEntry, ...]:
        """Every stored entry in its place, the same objects while it stays there.

        A commit that appends to the tail carries the stored entries forward
        (`model_copy`), so planning it reads only what it appended.
        """

        derived = _derived(self)
        if derived.stored is None:
            derived.stored = _stored_entries(self)
        return derived.stored

    def tail_ids(self) -> frozenset[str]:
        """The id of every tail entry."""

        derived = _derived(self)
        if derived.tail_ids is None:
            derived.tail_ids = frozenset(entry.id for entry in self.tail)
        return derived.tail_ids

    def model_copy(
        self, *, update: Mapping[str, object] | None = None, deep: bool = False
    ) -> Self:
        copied = super().model_copy(update=update, deep=deep)
        if not deep:
            _carry_sections_index(self, copied)
        return copied

    def bumped(self) -> tuple[ContextSections, int]:
        """This snapshot one version later, and that version."""

        version = self.head.version + 1
        return (
            self.model_copy(
                update={"head": self.head.model_copy(update={"version": version})}
            ),
            version,
        )

    def appended(self, entry: ContextEntry) -> ContextSections:
        """Append one fact to the tail at a new version, once per id."""

        if entry.id in self.tail_ids():
            return self
        sections, version = self.bumped()
        return sections.model_copy(
            update={
                "tail": (*sections.tail, entry.model_copy(update={"version": version}))
            }
        )

    def requested(self, request: MaintenanceRequest) -> ContextSections:
        """Ask for Maintenance once per request identity."""

        if any(item.request_id == request.request_id for item in self.head.requests):
            return self
        update: dict[str, object] = {
            "requests": (*self.head.requests, request)[-MAINTENANCE_REQUEST_LIMIT:]
        }
        if request.reason.startswith(BUDGET_REASON_PREFIX):
            update["budget_requested_for"] = self.head.published_version
        return self.model_copy(update={"head": self.head.model_copy(update=update)})

    def staged_edits_of(
        self, run_id: RunId | None = None, *, inference_id: OperationId | None = None
    ) -> bool:
        """Whether this Maintenance inference already staged an edit."""

        staged = self.head.maintenance
        if staged is None or not staged.matches(run_id, inference_id=inference_id):
            return False
        return (
            staged.standing != self.standing
            or staged.history != self.history
            or tuple(entry.id for entry in staged.tail) != staged.frozen_tail
            or any(entry.version > staged.frozen_version for entry in staged.tail)
        )

    def wants_budget_request(self) -> bool:
        """Whether an over-budget render should ask for Maintenance now."""

        head = self.head
        return head.maintenance is None and head.budget_requested_for != (
            head.published_version
        )


class ContextEditEntry(BaseModel):
    """One element of an edited list; an unchanged entry carries only its id."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str | None = Field(default=None, max_length=256)
    kind: str | None = Field(default=None, min_length=1, max_length=64)
    text: str | None = None
    sources: tuple[str, ...] | None = None


class ContextEntryRead(BaseModel):
    """One entry as the code read it: its id and the digest of what it showed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    digest: str


class ContextSegmentEdit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base: tuple[ContextEntryRead, ...] = Field(default=(), max_length=_EDIT_LIMIT)
    entries: tuple[ContextEditEntry, ...] = Field(default=(), max_length=_EDIT_LIMIT)


class CitedReads(BaseModel):
    """The source versions one reference of an edit rested on when it settled."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: str
    reads: tuple[SourceRead, ...]


class EditSources(BaseModel):
    """The recorded reads behind one context edit, resolved at its settlement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cited: tuple[CitedReads, ...] = ()
    # The versions the editing inference itself read: an entry it rewrote
    # rests on these where it already rested on the same source.
    renewed: tuple[SourceRead, ...] = ()

    def reads_for(
        self, earlier: tuple[SourceRead, ...], sources: tuple[str, ...] | None
    ) -> tuple[SourceRead, ...]:
        """What an edited entry rests on: what it did before, and what it cites."""

        renewed = {read.source: read for read in self.renewed}
        kept = tuple(renewed.get(read.source, read) for read in earlier)
        held = {read.source for read in kept}
        cited = tuple(
            read
            for item in self.cited
            if sources is not None and item.reference in sources
            for read in item.reads
            if read.source not in held
        )
        return bounded_reads(latest_reads((*kept, *cited)), ENTRY_READ_LIMIT)


NO_EDIT_SOURCES = EditSources()


class ContextEdit(BaseModel):
    """What one CodeRun's code left in ``me.context``, against what it read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(ge=0)
    standing: ContextSegmentEdit | None = None
    history: ContextSegmentEdit | None = None
    tail: ContextSegmentEdit | None = None
    state: ContextSegmentEdit | None = None


def assemble_sections(
    head: ContextSectionsHead | None, entries: tuple[StoredContextEntry, ...]
) -> ContextSections:
    """Rebuild the snapshot from its two stored partitions."""

    ordered = sorted(entries, key=lambda item: item.order)
    return ContextSections(
        head=ContextSectionsHead() if head is None else head,
        **{
            segment.value: tuple(
                item.entry for item in ordered if item.segment is segment
            )
            for segment in STORED_SEGMENTS
        },
    )


class _SectionsDerived:
    """What one sections value derived, each part built when first asked.

    It holds the lists it was derived from, not the value, so it dies with
    the last value that holds them.
    """

    __slots__ = ("__weakref__", "history", "standing", "stored", "tail", "tail_ids")

    def __init__(
        self,
        sections: ContextSections,
        *,
        stored: tuple[StoredContextEntry, ...] | None = None,
        tail_ids: frozenset[str] | None = None,
    ) -> None:
        self.standing = sections.standing
        self.history = sections.history
        self.tail = sections.tail
        self.stored = stored
        self.tail_ids = tail_ids

    def derives(self, sections: ContextSections) -> bool:
        """Whether `sections` holds these lists, or a tail equal to this one."""

        if (
            self.history is not sections.history
            or self.standing is not sections.standing
        ):
            return False
        mine, theirs = self.tail, sections.tail
        if mine is theirs:
            return True
        if len(mine) != len(theirs):
            return False
        same = identical_prefix_length(mine, theirs)
        return len(mine) - same <= _COMPARED_BY_VALUE and mine[same:] == theirs[same:]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _SectionsDerived):
            return NotImplemented
        return all(
            mine is None or theirs is None or mine == theirs
            for mine, theirs in (
                (self.stored, other.stored),
                (self.tail_ids, other.tail_ids),
            )
        )


_DERIVED: DerivedIndex[ContextSections, _SectionsDerived] = DerivedIndex()
# Each derivation by the identity of the first entry of its tail. A value
# rebuilt around an equal tail (a validated copy, whose new entries are equal
# objects) finds what its predecessor carried; it is checked to hold the same
# standing and history lists and an equal tail before it is used.
_DERIVED_BY_TAIL: WeakValueDictionary[int, _SectionsDerived] = WeakValueDictionary()
# How many trailing tail entries of a found value may be compared by value.
_COMPARED_BY_VALUE = 64


def _derived(sections: ContextSections) -> _SectionsDerived:
    held = _DERIVED.held(sections)
    if held is not None:
        return held
    tail = sections.tail
    found = _DERIVED_BY_TAIL.get(id(tail[0])) if tail else None
    if found is None or not found.derives(sections):
        found = _SectionsDerived(sections)
        if tail:
            _DERIVED_BY_TAIL[id(tail[0])] = found
    return _DERIVED.remember(sections, found)


def _stored_entries(sections: ContextSections) -> tuple[StoredContextEntry, ...]:
    return tuple(
        StoredContextEntry(segment=segment, order=order, entry=entry)
        for segment in STORED_SEGMENTS
        for order, entry in enumerate(sections.segment(segment))
    )


def _carry_sections_index(
    previous: ContextSections, resulting: ContextSections
) -> None:
    """Hand `resulting` what `previous` derived, when only its tail grew."""

    if (
        resulting.standing is not previous.standing
        or resulting.history is not previous.history
    ):
        return
    held = _DERIVED.held(previous)
    if held is None:
        return
    before, after = previous.tail, resulting.tail
    if after is before:
        carried = held
    elif len(after) > len(before) and identical_prefix_length(before, after) == len(
        before
    ):
        added = after[len(before) :]
        carried = _SectionsDerived(
            resulting,
            stored=None
            if held.stored is None
            else (
                *held.stored,
                *(
                    StoredContextEntry(
                        segment=ContextSegment.TAIL, order=order, entry=entry
                    )
                    for order, entry in enumerate(added, len(before))
                ),
            ),
            tail_ids=None
            if held.tail_ids is None
            else held.tail_ids | {entry.id for entry in added},
        )
        _DERIVED_BY_TAIL[id(after[0])] = carried
    else:
        return
    remember_carried(
        _DERIVED,
        resulting,
        carried,
        rebuilt=lambda: _SectionsDerived(
            resulting,
            stored=_stored_entries(resulting),
            tail_ids=frozenset(entry.id for entry in resulting.tail),
        ),
        name="Context sections index",
    )


__all__ = [
    "ENTRY_SOURCE_LIMIT",
    "ENTRY_TEXT_CHARS",
    "INSTRUCTIONS_KIND",
    "NO_EDIT_SOURCES",
    "STORED_SEGMENTS",
    "CitedReads",
    "ContextEdit",
    "ContextEditEntry",
    "ContextEntry",
    "ContextEntryRead",
    "ContextSections",
    "ContextSectionsHead",
    "ContextSegment",
    "ContextSegmentEdit",
    "EditSources",
    "MaintenanceRequest",
    "StagedMaintenance",
    "StateOverride",
    "StoredContextEntry",
    "assemble_sections",
    "context_entry_id",
    "entry_digest",
]
