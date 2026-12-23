"""Canonical WorkItem projections shared by runtime and task tools."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.syscall import OperationState
from perdura.abi.json import JsonObject
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.context.work.publications import ResultPublication
from perdura.kernel.context.work.records import WorkRef
from perdura.kernel.context.work.result_reads import (
    NO_WORK_RESULTS,
    WorkResults,
)
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.context.work_ref_locations import WorkRefLocation
from perdura.primitive.identities import MessageId, WorkItemId


def project_work_item_handle_data(
    state: WorkState,
    work_item_id: WorkItemId,
    *,
    user_timezone: str | None,
    ref_locations: Mapping[MessageId, WorkRefLocation],
    operations: OperationState | None = None,
    results: WorkResults | None = None,
) -> JsonObject:
    """Project current state, citations and the latest immutable result metadata."""

    del user_timezone, operations
    item = state.require(work_item_id)
    head = item.results[-1] if item.results else None
    delivered = NO_WORK_RESULTS if results is None else results
    publications = delivered.work_publications(work_item_id)
    latest = publications[-1] if publications else None
    return {
        "work_item_id": str(item.work_item_id),
        "context_id": str(item.context_id),
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "phase": item.phase.value,
        "ref_records": [ref.model_dump(mode="json") for ref in item.refs],
        "ref_displays": list(work_ref_displays(item.refs, ref_locations)),
        "waiting_for": None
        if item.waiting_for is None
        else item.waiting_for.model_dump(mode="json"),
        "result": _project_publication(latest, delivered)
        if latest is not None
        else {
            "version": head.version,
            "title": head.title,
            "files": list(head.files),
            "at": float(head.completed_at),
        }
        if head
        else None,
    }


def _project_publication(
    publication: ResultPublication, results: WorkResults
) -> JsonObject:
    return {
        "version": max(ref.version for ref in publication.refs),
        "title": publication.title,
        "files": [ref.name for ref in publication.refs],
        "attachments": [f"result:{ref.version_id}" for ref in publication.refs],
        "at": float(max(results.resolve(ref).occurred_at for ref in publication.refs)),
    }


def project_work_terminal(
    state: WorkState, terminal: WorkTerminal, results: WorkResults
) -> JsonObject:
    """Preserve the outcome and result version of this exact committed transition."""
    item = state.require(terminal.work_item_id)
    if terminal.context_id != item.context_id:
        raise ValueError("Work terminal belongs to another Context")
    result: JsonObject | None
    if terminal.publication is not None:
        result = _project_publication(terminal.publication, results)
    elif terminal.legacy_result is not None:
        legacy = terminal.legacy_result
        result = {
            "version": legacy.version,
            "title": legacy.title,
            "files": list(legacy.files),
            "at": float(legacy.completed_at),
        }
    else:
        result = None
    return {
        "phase": terminal.phase.value,
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "result": result,
        "terminal_message_id": str(terminal.terminal_message_id),
    }


def work_ref_displays(
    refs: tuple[WorkRef, ...],
    locations: Mapping[MessageId, WorkRefLocation],
) -> tuple[str, ...]:
    """One line per citation and the mailbox coordinate where it was seen."""

    return tuple(_work_ref_display(ref, locations) for ref in refs)


def _work_ref_display(
    ref: WorkRef,
    locations: Mapping[MessageId, WorkRefLocation],
) -> str:
    label = "ref"
    location = locations.get(ref.message_id)
    if location is None:
        return f"{label} (no Mailbox coordinate)"
    return f"{label}@{location.coordinate} {location.excerpt or location.name}"


__all__ = [
    "project_work_item_handle_data",
    "work_ref_displays",
]
