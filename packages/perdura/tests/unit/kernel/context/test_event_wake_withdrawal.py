"""Below the work lifecycle no event wakes a Task; a message or a printing Step does.

Each case projects committed facts through the production Context message
registry, once as the complete runtime resolves it and once as a configuration without
event wakes resolves it, and reads the Task's wake and inbox inputs the
dispatcher and the next Step admission read.
"""

from __future__ import annotations

from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    SOURCE,
    STEP_ID,
    handle_operation,
    project_context_batch,
    state_with_active_step,
    subscription,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationOutcome, OperationState
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    FileChangeKind,
    FileEventValue,
    FireOrdinal,
    MsgActionSpec,
    SubscriptionId,
    TimerAtSource,
    TimerEventValue,
)
from perdura.abi.tool.handle_ready import HandleReady, WebDownloadIdentity
from perdura.app.ablation_surfaces import event_wake_mode
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.context.event_wake import delivery_wake_rule
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import EventFired, EventSubscriptionRegistered
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.parked_waker import (
    holds_a_declared_waker,
    operation_results_wake,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    StepSeq,
)
from pydantic import BaseModel

_OPERATION_ID = OperationId("background-operation")
_READY_ID = MessageId("ready-background-operation")
_REPORT_ID = MessageId("step-report")


_COMPLETE = AblationLevel.FULL
_BELOW_W = AblationLevel.MINUS_W


def _registry(level: AblationLevel) -> EffectiveMessageDefinitionRegistry:
    policy = AblationPolicy(level=level)
    return context_message_registry(delivery_wake_rule(event_wake_mode(policy)))


def _message(message_id: MessageId, name: MessageName, data: BaseModel) -> Message:
    return Message(
        meta=MessageMeta(id=message_id, name=name, source=SOURCE, at=OccurredAt(3)),
        data=data,
    )


def _handle_ready() -> Message:
    return _message(
        _READY_ID,
        HANDLE_READY,
        HandleReady(
            context_id=CONTEXT_ID,
            operation_id=_OPERATION_ID,
            owner_run_id=RUN_ID,
            identity=WebDownloadIdentity(
                download_id=str(_OPERATION_ID), url="https://example.invalid/page"
            ),
            operation="web.download",
            status=OperationOutcome.SUCCEEDED,
        ),
    )


def _printing_step_report() -> Message:
    return _message(
        _REPORT_ID,
        STEP_REPORT,
        StepReport(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=STEP_ID,
            index=StepSeq(0),
            mode=StepMode.NORMAL,
            outcome=StepReportOutcome.COMPLETED,
            text_output="still downloading",
        ),
    )


def _fired(message_id: str, source: FileEventValue | TimerEventValue) -> Message:
    return _message(
        MessageId(message_id),
        EVENT_FIRED,
        EventFired(
            subscription_id=SubscriptionId("subscription-1"),
            source=source,
            action=MsgActionSpec(text="ping"),
        ),
    )


def _file_firing() -> Message:
    return _fired(
        "fired-file",
        FileEventValue(
            path="inbox/report.csv",
            change=FileChangeKind.CREATED,
            occurred_at=OccurredAt(3),
        ),
    )


def _timer_firing() -> Message:
    ordinal = FireOrdinal(1)
    return _fired(
        "fired-timer",
        TimerEventValue(
            schedule_id=derive_event_schedule_id(
                SubscriptionId("subscription-1"), ordinal
            ),
            fired_at=OccurredAt(3),
            fire_ordinal=ordinal,
        ),
    )


def _project(
    level: AblationLevel, *facts: Message, state: ContextState | None = None
) -> ContextState:
    base = state_with_active_step() if state is None else state
    return project_context_batch(base, facts, definitions=_registry(level))


def _wakes(state: ContextState, level: AblationLevel) -> tuple[MessageId, ...]:
    lane = pending_lane_from(_registry(level))
    return next_step_wake_message_ids(state, state.run(RUN_ID), lane, _registry(level))


def _next_step_inbox(
    state: ContextState, level: AblationLevel
) -> tuple[MessageId, ...]:
    lane = pending_lane_from(_registry(level))
    return pending_inbox_ids_for_mode(state, state.run(RUN_ID), StepMode.NORMAL, lane)


def test_a_completing_handle_wakes_the_complete_runtime() -> None:
    state = _project(_COMPLETE, _handle_ready())

    assert _wakes(state, _COMPLETE) == (_READY_ID,)


def test_a_completing_handle_starts_no_step_below_the_work_lifecycle() -> None:
    state = _project(_BELOW_W, _handle_ready())

    assert _wakes(state, _BELOW_W) == ()
    assert _READY_ID in _next_step_inbox(state, _BELOW_W)


def test_the_step_a_printing_step_starts_carries_the_handle_ready() -> None:
    state = _project(_BELOW_W, _handle_ready(), _printing_step_report())

    assert _wakes(state, _BELOW_W) == (_REPORT_ID,)
    assert {_READY_ID, _REPORT_ID} <= set(_next_step_inbox(state, _BELOW_W))


def _watched() -> ContextState:
    return state_with_active_step().model_copy(update={"events": subscription()})


def test_a_file_firing_is_delivered_without_waking_or_opening_an_execution() -> None:
    complete = _project(_COMPLETE, _file_firing(), state=_watched())
    below = _project(_BELOW_W, _file_firing(), state=_watched())

    assert _wakes(complete, _COMPLETE) == (MessageId("fired-file"),)
    assert _wakes(below, _BELOW_W) == ()
    assert MessageId("fired-file") in _next_step_inbox(below, _BELOW_W)
    assert {item.message_id for item in below.conversation_inputs} == {
        item.message_id for item in complete.conversation_inputs
    }


def test_a_timer_firing_is_an_event_too() -> None:
    rule = subscription(source=TimerAtSource(fire_at=3)).subscriptions[0].subscription
    registered = _message(
        MessageId("timer-registered"),
        EVENT_SUBSCRIPTION_REGISTERED,
        EventSubscriptionRegistered(subscription=rule, timer_armed=True),
    )
    complete = _project(_COMPLETE, registered, _timer_firing())
    below = _project(_BELOW_W, registered, _timer_firing())

    assert _wakes(complete, _COMPLETE) == (MessageId("fired-timer"),)
    assert _wakes(below, _BELOW_W) == ()
    assert MessageId("fired-timer") in {
        item.message_id for item in below.conversation_inputs
    }


def test_a_running_operation_is_no_waker_below_the_work_lifecycle() -> None:
    state = state_with_active_step().model_copy(
        update={"operations": OperationState(operations=(handle_operation(),))}
    )

    def has_waker(level: AblationLevel) -> bool:
        definitions = _registry(level)
        return holds_a_declared_waker(
            state,
            RUN_ID,
            pending_lane=pending_lane_from(definitions),
            operation_results_wake=operation_results_wake(definitions),
            definitions=definitions,
        )

    assert has_waker(_COMPLETE)
    assert not has_waker(_BELOW_W)
