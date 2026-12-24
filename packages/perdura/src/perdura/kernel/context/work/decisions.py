"""Pure WorkItem command decisions."""

from __future__ import annotations

from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCompleted,
    WorkCreated,
    WorkItemDefinition,
    WorkItemRecord,
    WorkResultVersion,
    WorkStarted,
    WorkState,
    WorkUpdated,
)
from perdura.kernel.context.work.refusal_sentences import phase_refusal_sentence
from perdura.kernel.context.work.returns import WorkReturnRefused, check_work_return
from perdura.kernel.context.work.state import (
    WorkRefusal,
    WorkTransitionError,
    next_phase,
)


def decide_create_work_item(
    command: CreateWorkItem,
    state: WorkState,
) -> WorkCreated:
    """Pure creation decision.

    The refs on the command are the refs that are committed. This function
    does not classify them and does not read a referenced Message.
    """

    if state.get(command.work_item_id) is not None:
        raise WorkTransitionError(
            f"decide_create_work_item: WorkItem already exists; id={command.work_item_id!r}"
        )
    if len(command.initial_refs) != len(frozenset(command.initial_refs)):
        raise WorkTransitionError("initial WorkItem refs require unique MessageIds")
    return WorkCreated(
        work_item=WorkItemDefinition(
            created_by_run_id=command.run_id,
            created_from_step_id=command.step_id,
            work_item_id=command.work_item_id,
            context_id=command.context_id,
            goal=command.goal,
            done_when=command.done_when,
            origin=command.origin,
            delegation=command.delegation,
        ),
        initial_refs=command.initial_refs,
    )


def _require_phase(item: WorkItemRecord, trigger: str, *, call: str) -> None:
    """`next_phase` for a call the Agent made: a refusal states the state it is in.

    `next_phase` is a pure `(phase, trigger)` function and cannot name the
    WorkItem, so the caller that holds it turns the refusal into a
    `WorkRefusal` whose sentence names the goal. The phase, trigger and allowed
    triggers are the cause's own, so the guides keyed on them are unchanged.
    """

    try:
        next_phase(item.phase, trigger)
    except WorkTransitionError as cause:
        raise WorkRefusal(
            str(cause),
            agent_sentence=phase_refusal_sentence(call, item.goal, item.phase),
            phase=cause.phase,
            trigger=cause.trigger,
            allowed_triggers=cause.allowed_triggers,
        ) from cause


def decide_start_work_item(command: StartWorkItem, state: WorkState) -> WorkStarted:
    item = state.require(command.work_item_id)
    _require_phase(item, "start", call="reopen")
    return WorkStarted(
        run_id=command.run_id,
        step_id=command.step_id,
        work_item_id=command.work_item_id,
    )


def decide_update_work_item(command: UpdateWorkItem, state: WorkState) -> WorkUpdated:
    item = state.require(command.work_item_id)
    if item.phase.is_terminal:
        raise WorkRefusal(
            "cannot update a terminal WorkItem",
            agent_sentence=phase_refusal_sentence("update", item.goal, item.phase),
            phase=item.phase,
            trigger="update",
        )
    return WorkUpdated(
        run_id=command.run_id,
        step_id=command.step_id,
        work_item_id=item.work_item_id,
        goal=command.goal,
        done_when=command.done_when,
        waiting_for=command.waiting_for,
        progress=command.progress,
    )


def decide_complete_work_item(
    command: CompleteWorkItem,
    state: WorkState,
) -> WorkCompleted:
    """Pure completion decision: a WorkItem moves from active to completed.

    Completing a WorkItem runs no model judgement, so this decision
    resolves nothing, reads no configuration and does no I/O. It admits the
    transition unless the FSM refuses the phase or the returned value is a
    placeholder or misses the shape the delegator declared in ``returns``.

    The persisted ``done_when`` clauses are untouched here as everywhere: they
    are the results the Agent wrote, not a condition the runtime evaluates.
    """

    item = state.require(command.work_item_id)
    _require_phase(item, "complete", call="complete")
    returns = None if item.delegation is None else item.delegation.returns
    if returns is not None and command.returned is None:
        raise WorkRefusal(
            "completion lacks the declared result",
            agent_sentence=(
                "This WorkItem was delegated with returns=; pass result= to "
                "complete it. It stays active."
            ),
            phase=item.phase,
            trigger="complete",
        )
    if command.returned is not None:
        try:
            check_work_return(command.returned.value, returns)
        except WorkReturnRefused as refusal:
            raise WorkRefusal(
                str(refusal),
                agent_sentence=f"{refusal} The WorkItem stays active.",
                phase=item.phase,
                trigger="complete",
            ) from None
    return WorkCompleted(
        run_id=command.run_id,
        step_id=command.step_id,
        work_item_id=command.work_item_id,
        returned=command.returned,
        sources=command.sources,
        result=WorkResultVersion(
            **command.result.model_dump(),
            version=len(item.results) + 1,
            goal=item.goal,
            done_when=item.done_when,
        )
        if command.result is not None
        else None,
    )
