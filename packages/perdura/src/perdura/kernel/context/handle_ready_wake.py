"""Whether one pending `handle.ready` is worth an inference Step by itself.

This is the half of the rule that a wait covers every Handle it started
that carries the benefit. The wait contract lets an Agent say "wake me when all sixteen have
landed"; without this, `handle.ready` stays `WakeAlways()` and the Task is still
woken sixteen times -- now failing to resolve on the first fifteen, which is
strictly worse than before.

It narrows a *wake*, never a delivery. Every `handle.ready` still enters the
owning Task's inbox and is rendered on the next Step that Task runs for any
reason, which is the distinction `WakeNever`'s own docstring already draws
("Inbox context only: this Message never runs a Step by itself"). A suppressed
readiness fact is not hidden from the Agent; it is simply not, on its own, a
reason to think.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_visibility import (
    AgentVisibleWaitBinding,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    OwnRunAudience,
    WakeWhen,
)
from perdura.abi.tool.handle_ready import HandleReady
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkItemRecord, WorkResolutionMessage
from perdura.kernel.context.work.wait import (
    MessageCarrier,
    MessageWorkWait,
    OperationWorkWait,
    WaitSatisfaction,
    classify_wait_satisfaction,
    message_matches,
)
from perdura.kernel.operation.handle_wait_messages import prior_handle_readiness
from perdura.kernel.run.inbox_lane import wait_candidate_deliveries


def handle_ready_wakes_owner(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    """Wake unless this readiness belongs to a wait that is still going.

    Three cases, and two of them wake:

    - no active wait of this Task's covers this `handle.ready` -- wake, exactly
      as `WakeAlways()` did, because nothing is accumulating it (a settled
      goal's quiet is the Context-level rule `context_input_wakes` applies to
      every runtime notice);
    - the wait it covers is now satisfied, or can never be satisfied -- wake,
      because the Agent has something to do either way;
    - the wait it covers is still unsatisfied and still satisfiable -- do not
      wake, because the only thing the Agent could do is suspend again.

    The unsatisfiable case is not an optimisation: a conjunctive wait one of
    whose Handles failed is finished, and telling the Agent at the deadline
    instead of at the failure would re-create, in a slower form, exactly the
    cost this design removes.
    """

    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=HandleReady,
        location="job.handle_ready_wake.payload",
    )
    return input_wakes_owner(message, context, payload=payload)


def input_wakes_owner(
    message: Message,
    context: MessageVisibilityContext,
    *,
    payload: HandleReady | None = None,
) -> bool:
    """A Context-owned wait covers arrivals across execution boundaries.

    The registration retains the Run that admitted it for candidate history;
    suspension and a new Run do not withdraw that registered commitment.
    """

    state = require_closed_frozen_model_instance(
        context.committed_state,
        model_type=ContextState,
        location="job.handle_ready_wake.committed_state",
    )
    # A covering wait's `cel_condition` is read over the Agent-visible
    # message, which only the presentation registry can produce, so this
    # predicate cannot decide a wake without the view its context carries
    # (WAIT-VIEW-001). `resolve_run_delivery` binds it on every context it
    # builds; a context built without one is a caller defect, named here
    # rather than answered with a silent "nothing matched".
    if not any(
        item.context_id == context.context_id and item.active_wait is not None
        for item in state.work.items
    ):
        return True
    view = context.wait_message_view
    if view is None:
        raise ValueError(
            "job.handle_ready_wake: MessageVisibilityContext carries no "
            f"wait_message_view; task_id={context.run_id!r} "
            f"message_id={message.meta.id!r}"
        )
    covering = tuple(
        satisfaction
        for item in state.work.items
        if item.context_id == context.context_id
        and item.active_wait is not None
        and (
            satisfaction := _covering_wait_satisfaction(
                state,
                item,
                message,
                payload,
                view,
            )
        )
        is not None
    )
    if not covering:
        return True
    # Two WorkItems of one Task may await the same Handle. Suppress only when
    # every wait covering this readiness is still going: a missed wake parks a
    # Task that had something to do, while an extra wake is merely the
    # behaviour this narrowing replaced. The asymmetry decides the tie.
    return any(
        satisfaction is not WaitSatisfaction.SATISFIABLE for satisfaction in covering
    )


def _covering_wait_satisfaction(
    state: ContextState,
    item: WorkItemRecord,
    message: Message,
    payload: HandleReady | None,
    view: AgentVisibleWaitBinding,
) -> WaitSatisfaction | None:
    """Classify the WorkItem's wait, or `None` if it does not cover this Message.

    The candidate is included exactly once, whether a caller is projecting it
    or reading it from the committed inbox at a scheduling boundary.
    """

    registration = item.active_wait
    if registration is None:
        return None
    if isinstance(registration.wait, OperationWorkWait):
        if payload is None:
            return None
        operation_id = payload.operation_id
        if operation_id not in registration.wait.operation_ids:
            return None
        status = payload.status
        if status is not OperationOutcome.SUCCEEDED:
            return WaitSatisfaction.UNSATISFIABLE
        terminal_ids = {
            awaited
            for awaited in registration.wait.operation_ids
            if (operation := state.operations.get(awaited)) is not None
            and operation.outcome is not None
        }
        terminal_ids.add(operation_id)
        return (
            WaitSatisfaction.SATISFIED
            if terminal_ids == set(registration.wait.operation_ids)
            else WaitSatisfaction.SATISFIABLE
        )
    if not isinstance(registration.wait, MessageWorkWait):
        return None
    registration_position = registration.registration_position
    if registration_position is None:
        return None
    if not any(
        message_matches(match, message, view=view)
        for match in registration.wait.matches
    ):
        return None
    committed: tuple[MessageCarrier, ...] = tuple(
        WorkResolutionMessage(
            meta=state.inbox.frame(delivery.message_id).meta,
            # The frame carries its payload as a JSON value now, not as the
            # JSON text of one, so there is nothing left to parse here.
            data=state.inbox.frame(delivery.message_id).payload,
        )
        for delivery in (
            *prior_handle_readiness(
                state.inbox, registration.wait, registration_position
            ),
            *wait_candidate_deliveries(
                state.inbox,
                after_position=registration_position,
            ),
        )
    )
    return classify_wait_satisfaction(
        registration.wait.matches,
        (
            *tuple(item for item in committed if item.meta.id != message.meta.id),
            message,
        ),
        view=view,
    )


# `handle.ready` keeps the owner audience every other owner-targeted fact has --
# the delivery is unchanged -- and narrows only its wake. An Agent that started
# sixteen Handles and asked to be woken when all sixteen are ready was, under
# WakeAlways, woken sixteen times and able to act on none of the first fifteen.
HANDLE_READY_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="owner_run_id"),
    wake=WakeWhen(
        condition=MessageVisibilityCondition(
            predicate=handle_ready_wakes_owner,
            rule=(
                "Wakes the owning Task unless this readiness belongs to one of "
                "that Task's active Message waits which is still unsatisfied "
                "and still satisfiable. A readiness no wait covers wakes the "
                "Task; the one that "
                "completes a wait wakes it; and a Handle that ended "
                "non-successfully wakes it at once, because a conjunctive wait "
                "it belongs to can no longer be satisfied and waiting on it is "
                "pure loss. Only the wake is narrowed: a suppressed readiness "
                "is still delivered, still consumed, and still rendered on the "
                "next Step something actionable admits."
            ),
        )
    ),
)


__all__ = [
    "HANDLE_READY_VISIBILITY",
    "handle_ready_wakes_owner",
]
