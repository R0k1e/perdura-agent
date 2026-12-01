"""Pure WorkItem Message state reducers."""

from __future__ import annotations

from perdura.kernel.context.work.condition_failure import WorkWaitConditionFailed
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkItemRecord,
    WorkRef,
    WorkStarted,
    WorkState,
    WorkUpdated,
    WorkWaitDeadlineNoticed,
    WorkWaitRegistered,
    WorkWaitRegistration,
    WorkWaitResolved,
    WorkWaitWithdrawn,
)
from perdura.kernel.context.work.reply_refusal import WorkWaitReplyRefused
from perdura.kernel.context.work.state import (
    WorkTransitionError,
    item_for_registration,
    next_phase,
    replace_item,
)
from perdura.primitive.identities import MessageId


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
    return replace_item(state, item.model_copy(update=updates))


def reduce_work_completed(state: WorkState, payload: WorkCompleted) -> WorkState:
    item = state.require(payload.work_item_id)
    return replace_item(
        state,
        item.model_copy(update={"phase": next_phase(item.phase, "complete")}),
    )


def reduce_work_cancelled(state: WorkState, payload: WorkCancelled) -> WorkState:
    item = state.require(payload.work_item_id)
    return replace_item(
        state,
        item.model_copy(
            update={
                "phase": next_phase(item.phase, "cancel"),
                "active_wait": None,
                "cancellation_outcome": payload.result,
            }
        ),
    )


def reduce_wait_registered(
    state: WorkState,
    payload: WorkWaitRegistered,
    *,
    registration_id: MessageId,
) -> WorkState:
    item = state.require(payload.work_item_id)
    return replace_item(
        state,
        item.model_copy(
            update={
                "active_wait": WorkWaitRegistration(
                    run_id=payload.run_id,
                    registration_id=registration_id,
                    wait=payload.wait,
                ),
            }
        ),
    )


def reduce_wait_resolved(state: WorkState, payload: WorkWaitResolved) -> WorkState:
    item = item_for_registration(state, payload.registration_id)
    if item.work_item_id != payload.work_item_id:
        raise WorkTransitionError(
            "reduce_wait_resolved: registration owner mismatch; "
            f"registration_id={payload.registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={payload.work_item_id!r}"
        )
    return replace_item(
        state,
        item.model_copy(update={"active_wait": None}),
    )


def reduce_wait_withdrawn(state: WorkState, payload: WorkWaitWithdrawn) -> WorkState:
    """Retract the named registration and return the WorkItem to ACTIVE.

    Clears only the subscription. The Work commitment remains ACTIVE; what
    differs from resolution is the trigger, and therefore what the log records
    about why the wait ended.
    """
    item = item_for_registration(state, payload.registration_id)
    if item.work_item_id != payload.work_item_id:
        raise WorkTransitionError(
            "reduce_wait_withdrawn: registration owner mismatch; "
            f"registration_id={payload.registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={payload.work_item_id!r}"
        )
    return replace_item(
        state,
        item.model_copy(update={"active_wait": None}),
    )


def reduce_wait_condition_failed(
    state: WorkState, payload: WorkWaitConditionFailed
) -> WorkState:
    """Record that this registration's owner has now been told, once.

    The registration itself is untouched -- same matches, same deadline, same
    position -- because an unevaluable condition is a fact about the
    expression, not a resolution or a withdrawal. The single
    bit written here is what makes the next failing candidate produce no
    second mailbox item.
    """

    item = item_for_registration(state, payload.registration_id)
    if item.work_item_id != payload.work_item_id:
        raise WorkTransitionError(
            "reduce_wait_condition_failed: registration owner mismatch; "
            f"registration_id={payload.registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={payload.work_item_id!r}"
        )
    registration = item.active_wait
    if registration is None:
        raise WorkTransitionError(
            "reduce_wait_condition_failed: the named registration is not held; "
            f"registration_id={payload.registration_id!r}"
        )
    return replace_item(
        state,
        item.model_copy(
            update={
                "active_wait": registration.model_copy(
                    update={"condition_failure_reported": True}
                )
            }
        ),
    )


def reduce_wait_deadline_noticed(
    state: WorkState, payload: WorkWaitDeadlineNoticed
) -> WorkState:
    """A deadline notice never resolves or otherwise mutates the wait it names.

    This is the bounded-wait invariant:
    the notice only proves the WorkItem still holds the exact registration it
    names, and returns the unchanged ``WorkState`` -- the message subscription
    (or lack of one, for a plain deadline) stays registered exactly as before,
    so a later-arriving Message still resolves it normally.
    """

    item = item_for_registration(state, payload.registration_id)
    if item.work_item_id != payload.work_item_id:
        raise WorkTransitionError(
            "reduce_wait_deadline_noticed: registration owner mismatch; "
            f"registration_id={payload.registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={payload.work_item_id!r}"
        )
    return state


def reduce_wait_reply_refused(
    state: WorkState, payload: WorkWaitReplyRefused
) -> WorkState:
    """A refusal fact writes no WorkItem state.

    Settlement is ``WorkWaitResolved`` with ``wake_reason=refused``, planned
    from this fact once it is in the waiting Task's inbox. This reducer only
    admits the name so recovery can fold the fact without treating it as an
    unknown Work Message.
    """

    del payload
    return state
