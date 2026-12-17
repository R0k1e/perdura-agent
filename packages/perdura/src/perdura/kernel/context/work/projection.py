"""Canonical WorkItem projections shared by runtime and task tools."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.syscall import OperationState
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import Message
from perdura.kernel.context.work.models import WorkCancelled, WorkCompleted, WorkState
from perdura.kernel.context.work.publications import ResultPublication, ResultStore
from perdura.kernel.context.work.records import WorkPhase, WorkRef
from perdura.kernel.context.work.wait_render import render_work_wait
from perdura.kernel.context.work_ref_locations import WorkRefLocation
from perdura.primitive.identities import MessageId, WorkItemId


def project_work_item_handle_data(
    state: WorkState,
    work_item_id: WorkItemId,
    *,
    user_timezone: str | None,
    ref_locations: Mapping[MessageId, WorkRefLocation],
    operations: OperationState | None = None,
    results: ResultStore | None = None,
) -> JsonObject:
    """Project current state, citations and the latest immutable result metadata."""

    item = state.require(work_item_id)
    head = item.results[-1] if item.results else None
    store = ResultStore() if results is None else results
    completions = store.work_completions(work_item_id)
    latest = completions[-1] if completions else None
    return {
        "work_item_id": str(item.work_item_id),
        "context_id": str(item.context_id),
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "phase": item.phase.value,
        "ref_records": [ref.model_dump(mode="json") for ref in item.refs],
        "ref_displays": list(work_ref_displays(item.refs, ref_locations)),
        "active_wait": (
            item.active_wait.model_dump(mode="json")
            if item.active_wait is not None
            else None
        ),
        "active_wait_display": (
            render_work_wait(
                item.active_wait.wait,
                user_timezone=user_timezone,
                operations=operations,
            )
            if item.active_wait is not None
            else ""
        ),
        "result": _project_publication(latest, store)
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
    publication: ResultPublication, store: ResultStore
) -> JsonObject:
    return {
        "version": max(ref.version for ref in publication.refs),
        "title": publication.title,
        "files": [ref.name for ref in publication.refs],
        "attachments": [f"result:{ref.version_id}" for ref in publication.refs],
        "at": float(max(store.resolve(ref).occurred_at for ref in publication.refs)),
    }


def project_work_terminal_fact(
    state: WorkState, message: Message, results: ResultStore
) -> JsonObject:
    """Preserve the outcome and result version of this exact committed transition."""
    terminal = message.data
    if not isinstance(terminal, (WorkCompleted, WorkCancelled)):
        raise ValueError("Expected a committed WorkItem terminal fact")
    item = state.require(terminal.work_item_id)
    result: JsonObject | None
    if isinstance(terminal, WorkCompleted):
        phase = WorkPhase.COMPLETED
        if terminal.publication is not None:
            result = _project_publication(terminal.publication, results)
        elif terminal.result is not None:
            legacy = terminal.result
            result = {
                "version": legacy.version,
                "title": legacy.title,
                "files": [resource.name for resource in legacy.resources],
                "at": float(message.meta.at),
            }
        else:
            result = None
    else:
        phase = WorkPhase.CANCELLED
        result = None
    return {
        "phase": phase.value,
        "goal": item.goal,
        "done_when": list(item.done_when or ()),
        "active_wait": None,
        "result": result,
        "terminal_message_id": str(message.meta.id),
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
