"""The stored snapshot of one Context's editable model context.

The Runtime freezes the prompt prefix at its first sending. Standing context
and work history are lists the Agent writes
in Maintenance; the tail is the list of raw facts since the last Maintenance,
appended when each fact commits; current state is derived from the Context's
other snapshots at read time. The prompt prefix holds the last state snapshot
and the digests of the rows told since then. Code reads live facts with the
Agent's hide or replace overrides applied. Every entry carries the snapshot version at which its
text was last set, which is what a later edit is checked against.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import ClassVar, Self
from weakref import WeakValueDictionary

from perdura.abi.execution.source_version import SourceRead, bounded_reads, latest_reads
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.plugin.media_delivery import MediaDeliveryReport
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
MEDIA_CHARS = 4_800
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


class Transience(StrEnum):
    STATE = "state"


class ContextEntry(BaseModel):
    """One entry of a section, as the prompt and ``me.context`` show it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    kind: str = Field(min_length=1, max_length=ENTRY_KIND_CHARS)
    text: str = Field(max_length=ENTRY_TEXT_CHARS)
    media: MediaRefBlock | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sources: tuple[str, ...] = Field(default=(), max_length=ENTRY_SOURCE_LIMIT)
    # The external sources the text rests on, each with the version it was
    # written from. A rewrite keeps them.
    reads: tuple[SourceRead, ...] = Field(
        default=(), max_length=ENTRY_READ_LIMIT, exclude_if=lambda value: not value
    )
    # The snapshot version at which this text was set.
    version: int = Field(default=0, ge=0)
    transient: bool | Transience = Field(
        default=False, exclude_if=lambda value: not value
    )

    def digest(self) -> str:
        """What a reader compares to tell whether this entry changed."""

        return entry_digest(self.kind, self.text, self.sources)


class ReaderEntry(ContextEntry):
    """An entry written for its reader, such as with times in the reader's zone.

    Its digest is of the text for no reader in particular, so that it changes
    with the fact and never with the reader.
    """

    plain_digest: str = Field(min_length=64, max_length=64, exclude=True)

    def digest(self) -> str:
        return self.plain_digest


def entry_digest(kind: str, text: str, sources: tuple[str, ...]) -> str:
    return sha256_hex("\x00".join((kind, text, *sources)))


class MessageEntry(BaseModel):
    """An entry that shows a Message as it is: the Message's row holds its text.

    ``chars`` is how long that text is, so that asking how full the list is
    reads no Message.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    message_id: MessageId
    chars: int = Field(ge=0)
    version: int = Field(default=0, ge=0)
    transient: ClassVar[bool] = False


class CodeEntry(BaseModel):
    """An entry that shows submitted code as it is: the CodeRun's row holds it.

    ``chars`` is how long its text is, as for a Message.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    code_run_id: str = Field(min_length=1, max_length=128)
    chars: int = Field(ge=0)
    version: int = Field(default=0, ge=0)
    transient: ClassVar[bool] = False


# An entry as it is stored: with its own text, or naming the object that holds it.
HeldEntry = ContextEntry | MessageEntry | CodeEntry


class StoredContextEntry(BaseModel):
    """One stored entry of the standing, history or tail list, in its place."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    segment: ContextSegment
    order: int = Field(ge=0)
    entry: HeldEntry

    @property
    def chars(self) -> int:
        """How much room this entry takes, including its image."""

        entry = self.entry
        if not isinstance(entry, ContextEntry):
            return entry.chars
        return len(entry.text) + (MEDIA_CHARS if entry.media is not None else 0)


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
    # as the Context is free; a source change waits for idle.
    urgent: bool = Field(default=False, exclude_if=lambda value: not value)


class PromptChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    text: str | None

    def render(self) -> str:
        return self.text if self.text is not None else f"{self.name} withdrawn"

    def entries(
        self, version: int, *, transient: bool | Transience = True
    ) -> tuple[ContextEntry, ...]:
        text = self.render()
        return tuple(
            ContextEntry(
                id=context_entry_id("change", str(version), self.name, str(offset)),
                kind="update",
                text=text[offset : offset + ENTRY_TEXT_CHARS],
                transient=transient,
                version=version + index + 1,
            )
            for index, offset in enumerate(range(0, len(text), ENTRY_TEXT_CHARS))
        )


class PromptPrefix(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    program: str
    system: str
    agent: str
    standing: str
    history: str
    told: tuple[tuple[str, str], ...]
    state: str | None = None

    def after(self, changes: tuple[PromptChange, ...]) -> Self:
        told = dict(self.told)
        for change in changes:
            if change.text is None:
                told.pop(change.name, None)
            else:
                told[change.name] = sha256_hex(change.text)
        return self.model_copy(update={"told": tuple(told.items())})


class PromptRoom(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    budget: int = Field(ge=0)
    input_limit: int = Field(ge=0)


class PromptSending(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    prefix: PromptPrefix
    whole_chars: int | None
    through: int
    window: int
    half_budget: int | None
    block: tuple[tuple[int, int], ...] = ()
    changes: tuple[ContextEntry, ...]
    unshown: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    leaving: tuple[str, ...] = ()
    kept_steps: tuple[int, ...] = ()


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
    unshown: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    leaving: tuple[str, ...] = ()
    kept_steps: tuple[int, ...] = ()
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
    """Everything about the sections that is not one of their entries.

    A row a development build wrote may hold more, such as its count of carried
    Steps, which nothing reads.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    version: int = Field(default=0, ge=0)
    # Whether the sections were seeded from what this Context held before
    # they existed; a Context created since is seeded empty at its first fact.
    seeded: bool = False
    # The version the latest Maintenance published, 0 before any.
    published_version: int = Field(default=0, ge=0)
    maintenance_end: int = 0
    refusals: tuple[MediaDeliveryReport, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    prefix: PromptPrefix | None = None
    refresh: bool = False
    folded_media: tuple[str, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    folded_refs: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    full: bool = False
    step_start: int = 1
    # Each sealed block records the position and displayed size of its entries.
    blocks: tuple[tuple[tuple[int, int], ...], ...] = ()
    steps: tuple[int, ...] = ()
    window: int = 10
    half_budget: int | None = None
    input_limit: int | None = None
    sent_chars: int = Field(default=0, ge=0)
    chars_per_token: dict[str, float] = Field(default_factory=dict)
    pending: tuple[HeldEntry, ...] | None = None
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

    def requested(self, request: MaintenanceRequest) -> ContextSections:
        """Ask for Maintenance once per request identity."""

        if any(item.request_id == request.request_id for item in self.head.requests):
            return self
        requests = (*self.head.requests, request)[-MAINTENANCE_REQUEST_LIMIT:]
        return self.model_copy(
            update={"head": self.head.model_copy(update={"requests": requests})}
        )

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


class _SectionsDerived:
    """What one sections value derived, each part built when first asked.

    It holds the lists it was derived from, not the value, so it dies with
    the last value that holds them.
    """

    __slots__ = ("__weakref__", "history", "standing", "tail", "tail_ids")

    def __init__(
        self,
        sections: ContextSections,
        *,
        tail_ids: frozenset[str] | None = None,
    ) -> None:
        self.standing = sections.standing
        self.history = sections.history
        self.tail = sections.tail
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
        mine, theirs = self.tail_ids, other.tail_ids
        return mine is None or theirs is None or mine == theirs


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
    "CodeEntry",
    "ContextEdit",
    "ContextEditEntry",
    "ContextEntry",
    "ContextEntryRead",
    "ContextSections",
    "ContextSectionsHead",
    "ContextSegment",
    "ContextSegmentEdit",
    "EditSources",
    "HeldEntry",
    "MaintenanceRequest",
    "MessageEntry",
    "PromptChange",
    "PromptPrefix",
    "PromptSending",
    "ReaderEntry",
    "StagedMaintenance",
    "StateOverride",
    "StoredContextEntry",
    "Transience",
    "context_entry_id",
    "entry_digest",
]
