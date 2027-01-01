"""What one Maintenance did to a Context's editable sections, and its use after.

The settlement that publishes a Maintenance records the effect: the estimated
context size on both sides, and the source ids of what it folded away, which
is what a later ``me.history(refs=...)`` names to read it back. Only the report
in ``maintenance_report`` reads them; no runtime path does.
"""

from __future__ import annotations

from collections.abc import Sequence

from perdura.kernel.context.context_sections import (
    ContextSections,
    ContextSectionsHead,
    StoredContextEntry,
)
from pydantic import BaseModel, ConfigDict, Field

# A character count over three is the runtime's context size estimate.
_CHARS_PER_TOKEN = 3
FOLDED_REF_LIMIT = 2000


def context_tokens(sections: ContextSections) -> int:
    """The estimated tokens of the stored standing, history and tail lists."""

    return (
        sum(
            len(entry.text)
            for entries in (sections.standing, sections.history, sections.tail)
            for entry in entries
        )
        // _CHARS_PER_TOKEN
    )


def retained_steps(
    head: ContextSectionsHead,
    tail: Sequence[StoredContextEntry],
    *,
    answering: frozenset[str] = frozenset(),
) -> tuple[int, ...]:
    """Choose a suffix of complete steps, keeping the newest even on its own."""

    starts = head.steps[max(0, len(head.steps) - head.window) :]
    if not starts or head.half_budget is None:
        return starts
    size = 0
    index = len(tail)
    for position in range(len(starts) - 1, -1, -1):
        while index and tail[index - 1].entry.version >= starts[position]:
            index -= 1
            entry = tail[index].entry
            if not entry.transient and entry.id not in answering:
                size += tail[index].chars
        if size > head.half_budget:
            return starts[min(position + 1, len(starts) - 1) :]
    return starts


def publish_maintenance(sections: ContextSections) -> ContextSections:
    """Publish a finished Maintenance revision in one step.

    The staged standing context and work history replace the live ones. The
    tail keeps the staged form of each frozen entry still present, every
    entry the Maintenance added, and every entry appended after the freeze.
    """

    staged = sections.head.maintenance
    if staged is None:
        return sections
    frozen = set(staged.frozen_tail) - set(staged.unshown)
    leaving = set(staged.leaving)
    tail = [entry for entry in staged.tail if entry.id not in leaving]
    staged_ids = {entry.id for entry in staged.tail}
    tail.extend(
        entry
        for entry in sections.tail
        if entry.id not in frozen and entry.id not in staged_ids and not entry.transient
    )
    kept = {entry.id for entry in tail}
    folded_media = tuple(
        entry.media.source_path
        for entry in sections.tail
        if entry.media is not None and entry.id not in kept
    )
    published, version = sections.bumped()
    return published.model_copy(
        update={
            "standing": staged.standing,
            "history": staged.history,
            "tail": tuple(tail),
            "head": published.head.model_copy(
                update={
                    "maintenance": None,
                    "folded_media": folded_media,
                    "published_version": version,
                    "steps": staged.kept_steps,
                    "pending": None,
                    "refresh": True,
                }
            ),
        }
    )


class MaintenanceEffect(BaseModel):
    """The context on both sides of one published Maintenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    before_tokens: int = Field(ge=0)
    after_tokens: int = Field(ge=0)
    # Entries removed or rewritten.
    folded_entries: int = Field(ge=0)
    # The sources only those entries named, the first of them when there are
    # more than the bound; `folded_ref_count` counts them all.
    folded_refs: tuple[str, ...] = Field(default=(), max_length=FOLDED_REF_LIMIT)
    folded_ref_count: int = Field(ge=0)


def measure_maintenance(sections: ContextSections) -> MaintenanceEffect:
    """What publishing the staged revision of these sections changes."""

    published = publish_maintenance(sections)
    before = (*sections.standing, *sections.history, *sections.tail)
    after = (*published.standing, *published.history, *published.tail)
    surviving = {(entry.id, entry.text) for entry in after}
    held = {(entry.id, entry.text) for entry in before}
    kept_refs = {
        ref
        for entry in after
        if (entry.id, entry.text) in held
        for ref in entry.sources
    }
    folded = [entry for entry in before if (entry.id, entry.text) not in surviving]
    refs = tuple(
        dict.fromkeys(
            ref for entry in folded for ref in entry.sources if ref not in kept_refs
        )
    )
    return MaintenanceEffect(
        before_tokens=context_tokens(sections),
        after_tokens=context_tokens(published),
        folded_entries=len(folded),
        folded_refs=refs[:FOLDED_REF_LIMIT],
        folded_ref_count=len(refs),
    )


__all__ = [
    "FOLDED_REF_LIMIT",
    "MaintenanceEffect",
    "context_tokens",
    "measure_maintenance",
    "publish_maintenance",
    "retained_steps",
]
