"""What one Maintenance did to a Context's editable sections, and its use after.

The settlement that publishes a Maintenance records the effect: the estimated
context size on both sides, and the source ids of what it folded away, which
is what a later ``me.history(refs=...)`` names to read it back. The report
reads those facts and the recorded history calls; no runtime path reads them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.kernel.context.context_sections import ContextEntry, ContextSections
from perdura.primitive.identities import MessageId, OccurredAt, OperationId
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState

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


def publish_maintenance(sections: ContextSections) -> ContextSections:
    """Publish a finished Maintenance revision in one step.

    The staged standing context and work history replace the live ones. The
    tail keeps the staged form of each frozen entry still present, every
    entry the Maintenance added, and every entry appended after the freeze.
    """

    staged = sections.head.maintenance
    if staged is None:
        return sections
    frozen = set(staged.frozen_tail)
    current = {entry.id: entry for entry in sections.tail}
    tail: list[ContextEntry] = []
    for entry in staged.tail:
        if entry.id not in frozen:
            tail.append(entry)
            continue
        live = current.get(entry.id)
        if live is None:
            continue
        tail.append(entry if entry.version > staged.frozen_version else live)
    staged_ids = {entry.id for entry in staged.tail}
    tail.extend(
        entry
        for entry in sections.tail
        if entry.id not in frozen and entry.id not in staged_ids
    )
    published, version = sections.bumped()
    return published.model_copy(
        update={
            "standing": staged.standing,
            "history": staged.history,
            "tail": tuple(tail),
            "head": published.head.model_copy(
                update={"maintenance": None, "published_version": version}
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


class MaintenanceRun(BaseModel):
    """One Maintenance inference and, once it published, what it did."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    inference_id: OperationId
    admitted_at: OccurredAt
    settled_at: OccurredAt | None
    phase: str
    before_tokens: int | None = None
    after_tokens: int | None = None
    folded_entries: int | None = None
    folded_refs: int | None = None
    # History calls after it that returned folded material, the distinct
    # folded sources they returned, and those over all folded sources.
    read_back_calls: int = 0
    read_back_refs: int = 0
    read_back_share: float | None = None


def _refs_read(operation: OperationRecord, context_id: str) -> tuple[str, ...]:
    """The sources one successful history call of this Context returned."""

    arguments = operation.request.arguments
    if (
        not isinstance(arguments, dict)
        or operation.request.name != ContextHostOperation.HISTORY.value
        or operation.outcome is not OperationOutcome.SUCCEEDED
        or arguments.get("context_id") != context_id
        or not arguments.get("refs")
        or operation.result is None
    ):
        return ()
    value = operation.result.value
    items = value.get("items") if isinstance(value, dict) else None
    if not isinstance(items, list):
        return ()
    return tuple(
        str(item["ref"])
        for item in items
        if isinstance(item, dict) and "ref" in item and "missing" not in item
    )


def maintenance_runs(
    state: ContextState,
    effects: Mapping[MessageId, MaintenanceEffect],
    *,
    since: float | None = None,
) -> tuple[MaintenanceRun, ...]:
    """Each Maintenance admitted since `since`, oldest first.

    `effects` are the recorded ones by the id of the settling Message. A read
    of a source counts for the latest Maintenance that had folded it by then.
    """

    admissions = sorted(
        (item for item in state.code_runs.admissions if item.maintenance),
        key=lambda item: float(item.admitted_at),
    )
    published = []
    for admission in admissions:
        lifecycle = admission.lifecycle
        if lifecycle is None or lifecycle.terminal_message_id is None:
            continue
        effect = effects.get(lifecycle.terminal_message_id)
        if effect is not None and lifecycle.settled_at is not None:
            published.append(
                (float(lifecycle.settled_at), admission.origin.operation_id, effect)
            )
    published.sort(key=lambda item: item[0])
    folded_by = [frozenset(effect.folded_refs) for _, _, effect in published]
    calls: dict[OperationId, int] = {}
    reads: dict[OperationId, set[str]] = {}
    context_id = str(state.record.context_id)
    for operation in state.operations.operations if published else ():
        refs = _refs_read(operation, context_id)
        if not refs:
            continue
        requested = float(operation.requested_at)
        counted: set[OperationId] = set()
        for ref in refs:
            for index in range(len(published) - 1, -1, -1):
                settled, inference_id, _ = published[index]
                if settled <= requested and ref in folded_by[index]:
                    reads.setdefault(inference_id, set()).add(ref)
                    counted.add(inference_id)
                    break
        for inference_id in counted:
            calls[inference_id] = calls.get(inference_id, 0) + 1
    rows = []
    for admission in admissions:
        if since is not None and float(admission.admitted_at) < since:
            continue
        identity = admission.origin.operation_id
        lifecycle = admission.lifecycle
        effect = (
            None
            if lifecycle is None or lifecycle.terminal_message_id is None
            else effects.get(lifecycle.terminal_message_id)
        )
        read = len(reads.get(identity, ()))
        rows.append(
            MaintenanceRun(
                inference_id=identity,
                admitted_at=admission.admitted_at,
                settled_at=None if lifecycle is None else lifecycle.settled_at,
                phase="unknown" if lifecycle is None else lifecycle.phase.value,
                before_tokens=None if effect is None else effect.before_tokens,
                after_tokens=None if effect is None else effect.after_tokens,
                folded_entries=None if effect is None else effect.folded_entries,
                folded_refs=None if effect is None else effect.folded_ref_count,
                read_back_calls=calls.get(identity, 0),
                read_back_refs=read,
                read_back_share=None
                if effect is None or not effect.folded_ref_count
                else read / effect.folded_ref_count,
            )
        )
    return tuple(rows)


__all__ = [
    "FOLDED_REF_LIMIT",
    "MaintenanceEffect",
    "MaintenanceRun",
    "context_tokens",
    "maintenance_runs",
    "measure_maintenance",
    "publish_maintenance",
]
