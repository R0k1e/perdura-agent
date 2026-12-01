"""Atomic settlement of a native Run's already-committed Work waits."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    reduce_schedule_message,
)
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.message_wait_admission import (
    PlannedMessageWaitAdmission,
    plan_message_wait_admission,
    work_wait_condition_failed_message,
)
from perdura.kernel.context.work.messages import reduce_work_message
from perdura.kernel.context.work.models import (
    ResolveWorkWait,
    WorkResolutionMessage,
    WorkState,
    WorkWaitResolutionEntry,
)
from perdura.kernel.context.work.operation_wait_admission import (
    plan_operation_wait_resolutions,
    settle_operation_waits,
)
from perdura.kernel.context.work.wait import MessageWorkWait
from perdura.kernel.context.work.wait_commands import (
    decide_refuse_work_wait,
    decide_resolve_work_wait,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.messages import STEP_STARTED
from perdura.kernel.run.wait_message_view import (
    ContextWaitMessageViews,
    RunWaitMessageViews,
)
from perdura.primitive.identities import OccurredAt, RunId


def plan_run_wait_settlements(
    state: ContextState,
    run_id: RunId,
    *,
    definitions: EffectiveMessageDefinitionRegistry,
    occurred_at: OccurredAt,
    report_condition_failures: bool,
) -> tuple[Message, ...]:
    state.run(run_id)
    positions = {
        registration.registration_id: registration.registration_position
        for item in state.work.waiting_items()
        if (registration := item.active_wait) is not None
        and isinstance(registration.wait, MessageWorkWait)
        and registration.registration_position is not None
    }
    views = ContextWaitMessageViews(state, definitions)
    admission = plan_message_wait_admission(
        run_id=run_id,
        inbox=state.inbox,
        work=state.work,
        schedules=state.schedules,
        registration_positions=positions,
        view=views(run_id),
        definitions=definitions,
    )
    messages, work, schedules = commit_message_wait_plans(
        admission,
        work=state.work,
        schedules=state.schedules,
        views=views,
        occurred_at=occurred_at,
        report_condition_failures=report_condition_failures,
    )
    planned = plan_operation_wait_resolutions(
        work=work, schedules=schedules, operations=state.operations
    )
    operation_messages, _, _ = settle_operation_waits(
        planned,
        work=work,
        schedules=schedules,
        operations=state.operations,
        occurred_at=occurred_at,
    )
    return (*messages, *operation_messages)


def commit_message_wait_plans(
    admission: PlannedMessageWaitAdmission,
    *,
    work: WorkState,
    schedules: ScheduleState,
    views: RunWaitMessageViews,
    occurred_at: OccurredAt,
    report_condition_failures: bool,
) -> tuple[tuple[Message, ...], WorkState, ScheduleState]:
    """Commit one planned message-wait pass, in the planner's order.

    Condition failures are reported before any resolution, so the reducer
    still finds every registration the planner named. Step admission reports
    them. The registering Step's exit does not: that fact's name is not an
    exit emission, and admission still reports a failure it finds held.
    """

    ordered: list[Message] = []
    if report_condition_failures:
        for reported in admission.condition_failures:
            failure_message = work_wait_condition_failed_message(
                reported,
                occurred_at,
            )
            work = reduce_work_message(work, failure_message)
            ordered.append(failure_message)
    for planned in admission.refusals:
        messages = decide_refuse_work_wait(
            work_item_id=planned.work_item_id,
            registration_id=planned.registration_id,
            refusal_message_id=planned.refusal_message_id,
            outbound_message_id=planned.outbound_message_id,
            message_id=planned.fact_message_id,
            occurred_at=occurred_at,
            work=work,
            schedules=schedules,
            deadline_cancel_message_id=planned.deadline_cancel_message_id,
        )
        for message in messages:
            _fold_wait_message(message, ordered)
            if message.meta.name == SCHEDULE_CANCELLED:
                schedules = reduce_schedule_message(schedules, message)
            elif message.meta.name != CONTEXT_CHANGED:
                work = reduce_work_message(work, message)
    for planned in admission.resolutions:
        messages = decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=planned.work_item_id,
                registration_id=planned.registration_id,
                resolutions=tuple(
                    WorkWaitResolutionEntry(
                        resolution_id=resolution.meta.id,
                        resolution_message=WorkResolutionMessage(
                            meta=resolution.meta,
                            data=resolution.data,
                        ),
                        resolution_position=resolution.position,
                    )
                    for resolution in planned.resolutions
                ),
                registration_position=planned.registration_position,
                message_id=planned.fact_message_id,
                occurred_at=occurred_at,
                deadline_cancel_message_id=planned.deadline_cancel_message_id,
            ),
            work,
            schedules,
            views=views,
            caused_by=planned.resolutions[0].delivery_message_id,
        )
        for message in messages:
            _fold_wait_message(message, ordered)
            if message.meta.name == SCHEDULE_CANCELLED:
                schedules = reduce_schedule_message(schedules, message)
            elif message.meta.name != CONTEXT_CHANGED:
                work = reduce_work_message(work, message)
    return tuple(ordered), work, schedules


def _fold_wait_message(message: Message, ordered: list[Message]) -> None:
    if message.meta.name == STEP_STARTED:
        raise ValueError(
            "Work wait settlement emitted an invalid Step fact; "
            f"name={message.meta.name!r}"
        )
    ordered.append(message)
