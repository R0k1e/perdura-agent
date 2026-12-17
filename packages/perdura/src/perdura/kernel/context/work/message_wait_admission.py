"""Admission planning for Message-backed Work waits.

The Message half of what `operation_wait_admission.py` does for the Operation
half: one pure pass over a Task's registered waits and its committed inbox,
answering which waits the deliveries so far satisfy and which conditions could
not be evaluated at all. Step admission calls it and turns the plan into the
one atomic batch that also starts the Step.

Both outcomes come from one pass because both read the same assignment: a
condition failure is discovered exactly where a match is attempted, and
evaluating every candidate twice would run the presentation pipeline twice.
"""

from __future__ import annotations

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.notice.message_visibility import AgentVisibleWaitBinding
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.work.command_messages import message as work_message
from perdura.kernel.context.work.condition_failure import (
    WorkWaitConditionFailed,
    condition_failure_payload,
    derive_work_wait_condition_failure_command_id,
)
from perdura.kernel.context.work.identity import derive_work_wait_resolution_command_id
from perdura.kernel.context.work.messages import WORK_WAIT_CONDITION_FAILED
from perdura.kernel.context.work.models import CanonicalWorkMessageData, WorkState
from perdura.kernel.context.work.reply_refusal import (
    WORK_WAIT_REPLY_REFUSED,
    WorkWaitReplyRefused,
    wait_names_outbound,
)
from perdura.kernel.context.work.wait import (
    MessageMatch,
    MessageWorkWait,
    assign_wait_matches,
    match_is_identity_addressed,
    wait_message_is_eligible,
)
from perdura.kernel.context.work.wait_decisions import pending_work_deadline
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.handle_wait_messages import prior_handle_readiness
from perdura.kernel.run.inbox_lane import wait_candidate_deliveries
from perdura.kernel.run.inbox_models import RunInboxState
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field


class PositionedInboxMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    position: LogPosition
    delivery_message_id: MessageId
    meta: MessageMeta
    data: CanonicalWorkMessageData


class PlannedWorkWaitResolution(BaseModel):
    """One settled wait and every Message identity its resolution will carry.

    ``resolutions`` is the whole satisfying assignment, one entry per match in
    the wait's own declaration order, because a conjunctive wait resolves on
    all of its matches or none of them.

    Both minted identities are siblings of the same virtual resolution Command
    id, so they are derived together here rather than at the construction site:
    a bounded wait resolved before its deadline also cancels the pending
    Schedule that deadline registered, and that cancellation needs an id as
    stable across a retry as the resolution's own.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    registration_position: LogPosition
    resolutions: tuple[PositionedInboxMessage, ...] = Field(min_length=1)
    fact_message_id: MessageId
    deadline_cancel_message_id: MessageId | None


class PlannedWorkWaitConditionFailure(BaseModel):
    """The one item a registration whose condition cannot be evaluated owes.

    One per registration, not one per candidate: the first failure in the
    planner's own deterministic candidate order is the one reported, and the
    fact's reducer then records that this registration has told its owner
    (WAIT-VIEW-004).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    payload: WorkWaitConditionFailed
    candidate_message_id: MessageId
    fact_message_id: MessageId


class PlannedWorkWaitRefusal(BaseModel):
    """One Message wait settled from a waiter-facing inbound-reply refusal.

    Distinct from ``PlannedWorkWaitResolution``: there is no matching
    assignment, ``wake_reason`` is ``refused``, and the planner never called
    ``message_matches`` on the refusal fact.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    registration_position: LogPosition
    refusal_message_id: MessageId
    outbound_message_id: MessageId
    fact_message_id: MessageId
    deadline_cancel_message_id: MessageId | None


class PlannedMessageWaitAdmission(BaseModel):
    """Everything one admission pass over a Task's Message waits determined."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    resolutions: tuple[PlannedWorkWaitResolution, ...] = ()
    refusals: tuple[PlannedWorkWaitRefusal, ...] = ()
    condition_failures: tuple[PlannedWorkWaitConditionFailure, ...] = ()


class PositionedWorkWaitRegistration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    registration_position: LogPosition


def plan_message_wait_admission(
    *,
    run_id: RunId,
    inbox: RunInboxState,
    work: WorkState,
    schedules: ScheduleState,
    registration_positions: dict[MessageId, LogPosition],
    view: AgentVisibleWaitBinding,
    definitions: EffectiveMessageDefinitionRegistry,
) -> PlannedMessageWaitAdmission:
    """Plan every wait this Task's committed deliveries now settle or refuse.

    Reads the whole inbox rather than the Step's own pending projection: a
    match may be satisfied by a Message an earlier Step already consumed, and
    a wait covering several Messages is exactly the case where that happens.
    The Step's
    mailbox is a separate question, answered by the lane projection.

    A wait that this pass resolves reports no condition failure even when some
    candidate failed on the way: the wait matched, so "it matches nothing
    until it is registered again" would be untrue of it.
    """

    planned: list[PlannedWorkWaitResolution] = []
    refused: list[PlannedWorkWaitRefusal] = []
    failed: list[PlannedWorkWaitConditionFailure] = []
    for item in sorted(
        work.waiting_items(), key=lambda candidate: str(candidate.work_item_id)
    ):
        registration = item.active_wait
        if registration is None:
            continue
        if not isinstance(registration.wait, MessageWorkWait):
            continue
        registration_position = registration_positions.get(registration.registration_id)
        if registration_position is None:
            continue
        candidates = _candidates_for_wait(
            inbox,
            run_id,
            registration.wait,
            registration_position=registration_position,
            definitions=definitions,
        )
        match_candidates, refusal_candidates = _partition_wait_candidates(candidates)
        refusal = _first_refusal_for_wait(registration.wait, refusal_candidates)
        assignment = assign_wait_matches(
            registration.wait.matches,
            match_candidates,
            view=view,
            eligible=lambda match, candidate, position=registration_position: (
                _candidate_is_eligible(
                    match,
                    candidate,
                    registration_position=position,
                )
            ),
        )
        if refusal is not None and _refusal_precedes_assignment(
            refusal, assignment.assigned
        ):
            payload = _reply_refused_payload(refusal.data)
            resolution_command_id = derive_work_wait_resolution_command_id(
                registration.registration_id,
                (refusal.meta.id,),
            )
            refused.append(
                PlannedWorkWaitRefusal(
                    work_item_id=item.work_item_id,
                    registration_id=registration.registration_id,
                    registration_position=registration_position,
                    refusal_message_id=refusal.meta.id,
                    outbound_message_id=payload.outbound_message_id,
                    fact_message_id=derive_message_id(resolution_command_id, 0),
                    deadline_cancel_message_id=(
                        derive_message_id(resolution_command_id, 1)
                        if pending_work_deadline(item, schedules) is not None
                        else None
                    ),
                )
            )
            continue
        if assignment.assigned is None:
            reported = assignment.condition_failures[:1]
            if reported and not registration.condition_failure_reported:
                failure = reported[0]
                command_id = derive_work_wait_condition_failure_command_id(
                    registration.registration_id
                )
                failed.append(
                    PlannedWorkWaitConditionFailure(
                        payload=condition_failure_payload(
                            work_item_id=item.work_item_id,
                            owner_context_id=item.context_id,
                            registration_id=registration.registration_id,
                            expression=failure.expression,
                            failure=failure.failure,
                        ),
                        candidate_message_id=failure.candidate.delivery_message_id,
                        fact_message_id=derive_message_id(command_id, 0),
                    )
                )
            continue
        resolution_command_id = derive_work_wait_resolution_command_id(
            registration.registration_id,
            tuple(candidate.delivery_message_id for candidate in assignment.assigned),
        )
        planned.append(
            PlannedWorkWaitResolution(
                work_item_id=item.work_item_id,
                registration_id=registration.registration_id,
                registration_position=registration_position,
                resolutions=assignment.assigned,
                fact_message_id=derive_message_id(resolution_command_id, 0),
                deadline_cancel_message_id=(
                    derive_message_id(resolution_command_id, 1)
                    if pending_work_deadline(item, schedules) is not None
                    else None
                ),
            )
        )
    return PlannedMessageWaitAdmission(
        resolutions=tuple(planned),
        refusals=tuple(refused),
        condition_failures=tuple(failed),
    )


def _positioned_delivery(
    inbox: RunInboxState,
    delivery_message_id: MessageId,
    position: LogPosition,
    definitions: EffectiveMessageDefinitionRegistry,
) -> PositionedInboxMessage:
    frame = inbox.frame(delivery_message_id)
    _, message = frame.framed_message(definitions)
    # The frame carries its payload as a JSON value, not as the JSON text of
    # one, so there is nothing left to parse here.
    return PositionedInboxMessage(
        position=position,
        delivery_message_id=delivery_message_id,
        meta=message.meta,
        data=message.data.model_dump(mode="json"),
    )


def _candidates_for_wait(
    inbox: RunInboxState,
    run_id: RunId,
    wait: MessageWorkWait,
    *,
    registration_position: LogPosition,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[PositionedInboxMessage, ...]:
    """Positional deliveries, plus replies an identity match may already hold.

    ``wait_candidate_deliveries`` is every delivery strictly after
    registration. An identity-addressed match also reads
    ``frames_replying_to``, which indexes a reply at any position. The two
    sequences are disjoint by that position cut and are returned in log order
    for the one assignment.
    """

    prior: dict[MessageId, LogPosition] = {
        delivery.message_id: delivery.position
        for delivery in prior_handle_readiness(inbox, wait, registration_position)
    }
    for match in wait.matches:
        reply_to = match.reply_to
        if not match_is_identity_addressed(match) or reply_to is None:
            continue
        referenced = tuple(
            frame
            for frame in inbox.frames_named(CONTEXT_MESSAGE_RECEIVED)
            if frame.framed_message(definitions)[1].meta.reply_to == reply_to
        )
        for frame in (*inbox.frames_replying_to(reply_to), *referenced):
            for delivery in inbox.deliveries_of_message(frame.message_id):
                if delivery.run_id != run_id:
                    continue
                if delivery.position > registration_position:
                    continue
                prior[delivery.message_id] = delivery.position
    ordered = tuple(sorted(prior.items(), key=lambda item: item[1])) + tuple(
        (delivery.message_id, delivery.position)
        for delivery in wait_candidate_deliveries(
            inbox,
            after_position=registration_position,
        )
    )
    return tuple(
        _positioned_delivery(inbox, message_id, position, definitions)
        for message_id, position in ordered
    )


def _candidate_is_eligible(
    match: MessageMatch,
    candidate: PositionedInboxMessage,
    *,
    registration_position: LogPosition,
) -> bool:
    return wait_message_is_eligible(
        candidate,
        position=candidate.position,
        registration_position=registration_position,
        match=match,
    )


def _partition_wait_candidates(
    candidates: tuple[PositionedInboxMessage, ...],
) -> tuple[tuple[PositionedInboxMessage, ...], tuple[PositionedInboxMessage, ...]]:
    matches: list[PositionedInboxMessage] = []
    refusals: list[PositionedInboxMessage] = []
    for candidate in candidates:
        if candidate.meta.name == WORK_WAIT_REPLY_REFUSED:
            refusals.append(candidate)
        else:
            matches.append(candidate)
    return tuple(matches), tuple(refusals)


def _reply_refused_payload(data: CanonicalWorkMessageData) -> WorkWaitReplyRefused:
    return WorkWaitReplyRefused.model_validate(data)


def _first_refusal_for_wait(
    wait: MessageWorkWait,
    refusals: tuple[PositionedInboxMessage, ...],
) -> PositionedInboxMessage | None:
    for candidate in refusals:
        payload = _reply_refused_payload(candidate.data)
        if wait_names_outbound(wait, payload.outbound_message_id):
            return candidate
    return None


def _refusal_precedes_assignment(
    refusal: PositionedInboxMessage | None,
    assigned: tuple[PositionedInboxMessage, ...] | None,
) -> bool:
    if refusal is None:
        return False
    if assigned is None:
        return True
    return refusal.position < min(candidate.position for candidate in assigned)


def work_wait_condition_failed_message(
    planned: PlannedWorkWaitConditionFailure,
    occurred_at: OccurredAt,
) -> Message:
    """The canonical fact one planned condition failure commits."""

    return work_message(
        WORK_WAIT_CONDITION_FAILED,
        planned.fact_message_id,
        occurred_at,
        planned.payload,
        caused_by=planned.candidate_message_id,
    )


def positioned_work_wait_registrations(
    *,
    mode: StepMode,
    work: WorkState,
    registration_positions: dict[MessageId, LogPosition],
) -> tuple[PositionedWorkWaitRegistration, ...]:
    if mode is not StepMode.NORMAL:
        return ()
    positioned: list[PositionedWorkWaitRegistration] = []
    for item in sorted(
        work.waiting_items(), key=lambda candidate: str(candidate.work_item_id)
    ):
        registration = item.active_wait
        if registration is None:
            continue
        if not isinstance(registration.wait, MessageWorkWait):
            continue
        registration_position = registration_positions.get(registration.registration_id)
        if registration_position is None:
            continue
        positioned.append(
            PositionedWorkWaitRegistration(
                work_item_id=item.work_item_id,
                registration_id=registration.registration_id,
                registration_position=registration_position,
            )
        )
    return tuple(positioned)


def registration_position(
    position: LogPosition | None,
    *,
    registration_id: MessageId,
) -> LogPosition:
    if position is None:
        raise ValueError(
            "step_admission: active Work wait has no registration position; "
            f"registration_id={registration_id!r}"
        )
    return position


__all__ = [
    "PlannedMessageWaitAdmission",
    "PlannedWorkWaitConditionFailure",
    "PlannedWorkWaitRefusal",
    "PlannedWorkWaitResolution",
    "PositionedInboxMessage",
    "PositionedWorkWaitRegistration",
    "plan_message_wait_admission",
    "positioned_work_wait_registrations",
    "registration_position",
    "work_wait_condition_failed_message",
]
