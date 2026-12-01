"""Plugin-owned memory models and exchange contracts.

The vocabulary is Open Knowledge Format v0.2. A concept is identified by its
`path`, described by `type`/`title`/`description`/`resource`/`tags`, and carries
the provenance, trust and lifecycle fields the format defines: `sources`,
`usage_window`, `generated`, `verified`, `status` and `stale_after`. Frontmatter
keys the format does not define land in `extensions` and are re-emitted verbatim.

Every timestamp-valued key is an instant, as the format states it:
`stale_after`, a usage window's bounds, a source's `last_modified` and an
event's `at`. A document that states one as a bare calendar date, as perdura
wrote them before, is read as the start of that day in UTC (`instant_of`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from enum import StrEnum

from perdura.primitive.text import clip_cell
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationInfo,
    field_validator,
)

type FrozenMemoryValue = (
    None
    | bool
    | int
    | float
    | str
    | tuple["FrozenMemoryValue", ...]
    | Mapping[str, "FrozenMemoryValue"]
)
"""Immutable JSON-shaped value for frozen memory models.

Distinct from `perdura.abi.json.JsonValue` (which uses mutable `list`/
`dict` for wire-format messages): `MemoryRecord` is a frozen Pydantic model,
so its extension values must be hashable/immutable (`tuple`/`Mapping`), not
the mutable wire-format shapes.
"""

HUMAN_ACTOR_PREFIX = "human:"
"""Actor prefix marking a human author; the top trust tier is keyed on it."""


class MemoryStatus(StrEnum):
    """Lifecycle state of one concept.

    An absent frontmatter `status` means `STABLE`, so this is never `None`
    downstream: the default is applied where the document is parsed.
    """

    DRAFT = "draft"
    STABLE = "stable"
    DEPRECATED = "deprecated"


class MemoryConceptType(StrEnum):
    """The concept types perdura itself writes.

    Bounds production only. Reading accepts any type string whatsoever, which is
    why `MemoryRecord.type` is `str` rather than this enum.
    """

    INSIGHT = "insight"
    DIARY = "diary"


class MemoryTrustTier(StrEnum):
    """Confidence in one concept, derived from `verified` and never stored.

    A stored verdict goes stale the moment the content changes, so no
    frontmatter key and no record field ever holds a tier.
    """

    UNVERIFIED = "unverified"
    MACHINE_CONFIRMED = "machine_confirmed"
    HUMAN_REVIEWED = "human_reviewed"


def instant_of(value: object) -> object:
    """A stated time as the instant it names, a bare date as its day's UTC start.

    The format requires an explicit offset; a calendar date or a time with no
    offset states none, and is read in UTC rather than refused. Any other
    value passes through for the field's own validation.
    """

    if isinstance(value, str):
        try:
            return instant_of(datetime.fromisoformat(value.strip()))
        except ValueError:
            return value
    if isinstance(value, datetime):
        return value if value.utcoffset() is not None else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    return value


_INSTANT_ADAPTER = TypeAdapter(datetime)


def instant_text(value: datetime) -> str:
    """The one spelling of an instant in a document, a read and a marker."""

    return str(_INSTANT_ADAPTER.dump_python(value, mode="json"))


class MemoryActorEvent(BaseModel):
    """One actor and when it acted, the shape of `generated` and of a `verified` entry.

    The format requires only the actor: an event a document states with no
    instant is read as it stands.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    by: str
    at: datetime | None = None

    @field_validator("at", mode="before")
    @classmethod
    def _read_at(cls, value: object) -> object:
        return instant_of(value)

    @field_validator("by")
    @classmethod
    def _require_actor(cls, value: str) -> str:
        normalized_actor = value.strip()
        if not normalized_actor:
            raise ValueError(
                "MemoryActorEvent._require_actor: by must be a non-empty actor "
                f"string; actual={value!r}"
            )
        return normalized_actor


class MemoryUsageWindow(BaseModel):
    """The date range every `usage_count` on this concept's sources is counted over.

    The range is not ordered-checked: a foreign document carrying a reversed
    window is consumed rather than refused. The start date's name is `from`
    wherever a window leaves this model - frontmatter and what a read returns
    alike - so the model serializes by alias itself; `from_` exists only
    because `from` cannot name a Python attribute.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
    )

    from_: datetime = Field(alias="from")
    to: datetime

    @field_validator("from_", "to", mode="before")
    @classmethod
    def _read_bound(cls, value: object) -> object:
        return instant_of(value)


class MemorySource(BaseModel):
    """One provenance entry stating what a concept was derived from.

    `resource` is the only required member: it names either an artifact a
    consumer can follow or a scope descriptor it cannot, and it is the one field
    that makes the entry mean anything. `id` is the key a body footnote cites to
    attribute a single claim to this entry. An entry may frame its own
    `usage_count` with a `usage_window` that overrides the concept's. A member
    the format does not define is kept as the document wrote it, so an entry
    another producer extended survives a round trip.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    resource: str
    id: str | None = None
    title: str | None = None
    author: str | None = None
    usage_count: int | None = None
    last_modified: datetime | None = None
    usage_window: MemoryUsageWindow | None = None

    @field_validator("last_modified", mode="before")
    @classmethod
    def _read_last_modified(cls, value: object) -> object:
        return instant_of(value)

    @field_validator("resource")
    @classmethod
    def _require_resource(cls, value: str) -> str:
        normalized_resource = value.strip()
        if not normalized_resource:
            raise ValueError(
                "MemorySource._require_resource: resource is required within a "
                f"source entry and must be non-empty; actual={value!r}"
            )
        return normalized_resource


def derive_trust_tier(verified: tuple[MemoryActorEvent, ...]) -> MemoryTrustTier:
    """Map one concept's verification events onto its trust tier.

    Single authority for the rule, so the index renderer and the handle
    projection cannot disagree about what a concept's tier is.
    """

    if not verified:
        return MemoryTrustTier.UNVERIFIED
    if any(event.by.startswith(HUMAN_ACTOR_PREFIX) for event in verified):
        return MemoryTrustTier.HUMAN_REVIEWED
    return MemoryTrustTier.MACHINE_CONFIRMED


class MemoryRecord(BaseModel):
    """One durable memory concept, shared across memory implementations.

    `path` is the concept's identity: the POSIX path of its markdown file
    inside one store's directory, ending in `.md`. Which store is a
    `ContextId`, never part of it. It is not a Host filesystem path and is
    not relative to any working directory.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    type: str
    title: str = ""
    content: str
    description: str = ""
    resource: str = ""
    tags: tuple[str, ...] = ()
    sources: tuple[MemorySource, ...] = ()
    usage_window: MemoryUsageWindow | None = None
    generated: MemoryActorEvent | None = None
    verified: tuple[MemoryActorEvent, ...] = ()
    status: MemoryStatus = MemoryStatus.STABLE
    stale_after: datetime | None = None
    extensions: Mapping[str, FrozenMemoryValue] = {}

    @field_validator("stale_after", mode="before")
    @classmethod
    def _read_stale_after(cls, value: object) -> object:
        return instant_of(value)

    @property
    def trust_tier(self) -> MemoryTrustTier:
        """This concept's trust tier, recomputed from `verified` on every read."""

        return derive_trust_tier(self.verified)

    @field_validator("path", "type")
    @classmethod
    def _require_non_empty(cls, value: str, info: ValidationInfo) -> str:
        normalized_value = value.strip()
        if not normalized_value:
            raise ValueError(
                f"MemoryRecord._require_non_empty: {info.field_name} must be "
                f"non-empty; actual={value!r}"
            )
        return normalized_value


def is_stale(record: MemoryRecord, *, now: datetime) -> bool:
    """Whether a concept's `stale_after` instant has been reached.

    Single authority for the staleness rule the format states: a concept is
    stale when `now >= stale_after`.
    """

    return record.stale_after is not None and now >= record.stale_after


def memory_record_markers(record: MemoryRecord, *, now: datetime) -> tuple[str, ...]:
    """The status a reader should know about one concept, in one fixed order.

    Single authority for the words, so a recalled-hit line cannot state a
    concept differently from another reader of the same record. A default
    status, an instant not yet reached and an unverified concept contribute
    nothing.
    """

    markers: list[str] = []
    if record.status is MemoryStatus.DRAFT:
        markers.append("draft")
    if record.status is MemoryStatus.DEPRECATED:
        markers.append("deprecated")
    if record.stale_after is not None and is_stale(record, now=now):
        markers.append(f"stale since {instant_text(record.stale_after)}")
    trust_tier = record.trust_tier
    if trust_tier is MemoryTrustTier.MACHINE_CONFIRMED:
        markers.append("machine-confirmed")
    if trust_tier is MemoryTrustTier.HUMAN_REVIEWED:
        markers.append("human-reviewed")
    return tuple(markers)


MEMORY_SEARCH_EXCERPT_CHARS = 240
"""How many characters of matched body text one search hit shows.

The one bound of a search excerpt: a runtime stops collecting matched lines
once it holds more than this, the tool surface cuts the excerpt at it, and
the manual states it.
"""


def memory_excerpt(matched_lines: tuple[str, ...]) -> str:
    """The matched body lines of one hit, one per line, cut at the excerpt bound.

    Single authority for what a search hit and a recalled hit show of a
    concept's body. No matched line is an empty excerpt: a hit that matched
    its title or frontmatter alone shows no body text it did not match.
    """

    matched_text = "\n".join(matched_lines)
    return clip_cell(matched_text, MEMORY_SEARCH_EXCERPT_CHARS)


class MemorySearchFilters(BaseModel):
    """Generic retrieval filters accepted by memory runtimes.

    `path_prefix` restricts results to concepts whose memory-store path begins
    with it. It narrows the path prefix; it is not a bundle or mount selector.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str | None = None
    tags: tuple[str, ...] = ()
    path_prefix: str | None = None


class MemorySearchHit(BaseModel):
    """One search result with an implementation-defined score.

    `matched_lines` are the body lines the query matched, in document order
    and without their surrounding space. It is empty when the query matched
    only outside the body, or when a runtime states none; nothing stands in
    for a match that is not there.
    """

    model_config = ConfigDict(frozen=True)

    record: MemoryRecord
    score: float = 0.0
    matched_lines: tuple[str, ...] = ()


class MemoryContextSnapshot(BaseModel):
    """Data-plane context returned by the active memory runtime.

    `prompt_text` is the store's root `index.md` as the file is, followed by
    the facts of what the indexes miss. The Agent writes each index; this
    snapshot does not generate one.
    """

    model_config = ConfigDict(frozen=True)

    prompt_text: str = ""
    metadata: Mapping[str, FrozenMemoryValue] = {}


__all__ = [
    "HUMAN_ACTOR_PREFIX",
    "MEMORY_SEARCH_EXCERPT_CHARS",
    "FrozenMemoryValue",
    "MemoryActorEvent",
    "MemoryConceptType",
    "MemoryContextSnapshot",
    "MemoryRecord",
    "MemorySearchFilters",
    "MemorySearchHit",
    "MemorySource",
    "MemoryStatus",
    "MemoryTrustTier",
    "MemoryUsageWindow",
    "derive_trust_tier",
    "instant_of",
    "instant_text",
    "is_stale",
    "memory_excerpt",
    "memory_record_markers",
]
