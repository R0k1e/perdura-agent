"""Pure WorkItem Message state reducers."""

from __future__ import annotations

from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkItemRecord,
    WorkRef,
    WorkStarted,
    WorkState,
    WorkUpdated,
)
from perdura.kernel.context.work.state import (
    WorkTransitionError,
    next_phase,
    replace_item,
)


def reduce_work_created(state: WorkState, payload: WorkCreated) -> WorkState:
    if state.get(payload.work_item.work_item_id) is not None:
        raise WorkTransitionError("reduce_work_created: WorkItem already exists")
    item = WorkItemRecord(
        work_item_id=payload.work_item.work_item_id,
        context_id=payload.work_item.context_id,
        created_by_run_id=payload.work_item.created_by_run_id,
        created_from_step_id=payload.work_item.created_from_step_id,
        activity_step_ids=(payload.work_item.created_from_step_id,)
        if payload.work_item.created_from_step_id is not None
        else (),
        goal=payload.work_item.goal,
        done_when=payload.work_item.done_when,
        origin=payload.work_item.origin,
        refs=tuple(
            WorkRef(message_id=message_id) for message_id in payload.initial_refs
        ),
    )
    return WorkState(items=(*state.items, item))


def reduce_work_started(state: WorkState, payload: WorkStarted) -> WorkState:
    item = state.require(payload.work_item_id)
    return replace_item(
        state, item.model_copy(update={"phase": next_phase(item.phase, "start")})
    )


def reduce_work_updated(state: WorkState, payload: WorkUpdated) -> WorkState:
    item = state.require(payload.work_item_id)
    updates: dict[str, object] = {}
    if payload.goal is not None:
        updates["goal"] = payload.goal
    if payload.done_when is not None:
        updates["done_when"] = payload.done_when
    if payload.waiting_for is not None:
        updates["waiting_for"] = payload.waiting_for
    return replace_item(state, item.model_copy(update=updates))


def reduce_work_completed(state: WorkState, payload: WorkCompleted) -> WorkState:
    item = state.require(payload.work_item_id)
    return replace_item(
        state,
        item.model_copy(
            update={"phase": next_phase(item.phase, "complete"), "waiting_for": None}
        ),
    )


def reduce_work_cancelled(state: WorkState, payload: WorkCancelled) -> WorkState:
    item = state.require(payload.work_item_id)
    return replace_item(
        state,
        item.model_copy(
            update={
                "phase": next_phase(item.phase, "cancel"),
                "cancellation_outcome": payload.result,
                "waiting_for": None,
            }
        ),
    )
