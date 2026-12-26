"""What each Maintenance of a Context did and whether its folded sources were read.

It goes through the whole history, so only an operator report on a connection
of its own asks it.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.kernel.context.maintenance_effect import MaintenanceEffect
from perdura.kernel.context.rows import INFERENCE, OPERATION, context_of
from perdura.kernel.messaging.row_pages import each
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, OccurredAt, OperationId
from pydantic import BaseModel, ConfigDict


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


def maintenance_settlements(rows: RowReader) -> tuple[MessageId, ...]:
    """The Messages that settled a Maintenance, which hold its effect."""

    return tuple(
        settled
        for admission in each(rows, INFERENCE)
        if admission.maintenance
        and admission.lifecycle is not None
        and (settled := admission.lifecycle.terminal_message_id) is not None
    )


def maintenance_runs(
    rows: RowReader,
    effects: Mapping[MessageId, MaintenanceEffect],
    *,
    since: float | None = None,
) -> tuple[MaintenanceRun, ...]:
    """Each Maintenance admitted since `since`, oldest first.

    `effects` are the recorded ones by the id of the settling Message. A read
    of a source counts for the latest Maintenance that had folded it by then.
    """

    admissions = sorted(
        (item for item in each(rows, INFERENCE) if item.maintenance),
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
    context_id = str(context_of(rows).context_id)
    for operation in each(rows, OPERATION) if published else ():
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
    runs = []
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
        runs.append(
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
    return tuple(runs)


__all__ = ["MaintenanceRun", "maintenance_runs", "maintenance_settlements"]
