"""Adapters from shared pure fact reducers to their sole Context owner."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
    revalidate_replaced_nodes,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.events.definitions import EventDecisionFields
from perdura.kernel.context.events.messages import reduce_event_message
from perdura.kernel.context.events.timer_reduction import reduce_event_timer
from perdura.kernel.context.scheduling.messages import reduce_schedule_message
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.definitions import WorkDecisionFields
from perdura.kernel.context.work.messages import reduce_work_message
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkUpdated,
)
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.context.work.state import replace_item
from perdura.kernel.legacy import steps as legacy_steps
from pydantic import BaseModel


def select_context_work(state: BaseModel) -> WorkDecisionFields:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.work.select"
    )
    return context.work, context.schedules, context.operations


def select_context_schedules(state: BaseModel) -> ScheduleState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.schedules.select"
    ).schedules


def reduce_context_work(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.work.reduce"
    )
    work = reduce_work_message(context.work, message)
    completed = message.data
    results = context.results
    if isinstance(completed, WorkCompleted) and completed.publication is not None:
        results = results.apply(completed.publication)
    if (
        isinstance(completed, WorkCompleted)
        and (result := completed.result) is not None
    ):
        item = work.require(completed.work_item_id)
        head = WorkResultHead(
            version=result.version,
            message_id=message.meta.id,
            title=result.title,
            completed_at=message.meta.at,
            file_count=len(result.resources),
            files=tuple(resource.name for resource in result.resources),
        )
        work = replace_item(
            work, item.model_copy(update={"results": (*item.results, head)})
        )
    trace = message.data
    step_owner = context
    if isinstance(trace, WorkCreated):
        step_id = trace.work_item.created_from_step_id
        run_id = trace.work_item.created_by_run_id
        work_item_id = trace.work_item.work_item_id
    elif isinstance(trace, (WorkStarted, WorkUpdated, WorkCompleted, WorkCancelled)):
        step_id = trace.step_id
        run_id = trace.run_id
        work_item_id = trace.work_item_id
    else:
        step_id = None

    step = None if step_id is None else legacy_steps.find_step(context, step_id)
    if step_id is not None and (step is None or step.run_id != run_id):
        if not isinstance(trace, WorkCreated):
            raise ValueError("Work mutation must name its exact Run and Step")
        # The Work creation's ownership validator owns this refusal.
        step = None
    if step is not None:
        item = work.require(work_item_id)
        if step.step_id not in item.activity_step_ids:
            work = replace_item(
                work,
                item.model_copy(
                    update={
                        "activity_step_ids": (*item.activity_step_ids, step.step_id)
                    }
                ),
            )
        if work_item_id not in step.work_item_ids:
            scoped = step.model_copy(
                update={
                    "work_item_ids": tuple(sorted((*step.work_item_ids, work_item_id)))
                }
            )
            step_owner = context.with_step_work(scoped)
    items = []
    for item in work.items:
        refs = []
        for ref in item.refs:
            posted = message_by_id(context.communication, ref.message_id)
            refs.append(
                ref.model_copy(update={"channel_id": posted.channel_id})
                if posted is not None and ref.channel_id != posted.channel_id
                else ref
            )
        items.append(
            item.model_copy(update={"refs": tuple(refs)})
            if tuple(refs) != item.refs
            else item
        )
    owned_items = tuple(items)
    owned_work = (
        work
        if owned_items == work.items
        else work.model_copy(update={"items": owned_items})
    )
    return revalidate_replaced_nodes(
        step_owner.model_copy(update={"work": owned_work, "results": results}),
        previous=context,
        model_type=ContextState,
        location="context.work.reduce",
    )


def reduce_context_schedule(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.schedules.reduce"
    )
    return context.model_copy(
        update={"schedules": reduce_schedule_message(context.schedules, message)}
    )


def reduce_context_observation(state: BaseModel, message: Message) -> BaseModel:
    del message
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.observation.reduce"
    )


def select_context_events(state: BaseModel) -> EventDecisionFields:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.events.select"
    )
    return context.events, context.schedules, context.record


def reduce_context_event(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.events.reduce"
    )
    return context.model_copy(
        update={
            "schedules": reduce_event_timer(context.schedules, context.events, message),
            "events": reduce_event_message(context.events, message),
        }
    )
