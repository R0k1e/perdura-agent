"""A refused inbound reply settles the Message wait that was holding it.

IM-REFUSE-001/002/003. The waiter-facing fact is already in the inbox (ingress
minted it). START_STEP, through the registered command definition, settles the
wait as ``wake_reason=refused`` without posting a matching Message.
"""

from __future__ import annotations

from helpers.context_definitions import context_commands, context_message_registry
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeLine,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.messages import (
    WORK_WAIT_REPLY_REFUSED,
    WORK_WAIT_RESOLVED,
    reduce_work_message,
)
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
    WorkWaitResolved,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.reply_refusal import (
    InboundReplyRefusalReason,
    WorkWaitReplyRefused,
    inbound_reply_refusal_cause,
)
from perdura.kernel.context.work.wait import (
    MessageMatch,
    MessageWorkWait,
    WorkWaitWakeReason,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.run.commands import StartStep
from perdura.kernel.run.definitions import START_STEP
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.inbox_projection import (
    message_is_inbox_eligible,
    project_run_inbox,
)
from perdura.kernel.run.messages import STEP_STARTED
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    WorkItemId,
)
from pydantic import BaseModel

_CONTEXT_ID = LONG_CONTEXT_ID
_RUN_ID = RunId("run-0")


def _base_state():
    recorded = long_context(runs=1, steps_per_run=2, messages_per_run=0).state
    run = recorded.run(_RUN_ID).model_copy(
        update={
            "step_ids": (),
            "phase": RunPhase.RUNNING,
            "attempt": AttemptOrdinal(1),
            "transition_message_id": _ENABLING_ID,
            "transitioned_at": _ENABLED_AT,
        }
    )
    return ContextState(
        record=recorded.record,
        communication=recorded.communication,
        runs=(run,),
        log_position=LogPosition(1),
    )


def _project(state, messages):
    for index, message in enumerate(messages, start=int(state.log_position) + 1):
        position = LogPosition(index)
        state = state.model_copy(
            update={
                "inbox": project_run_inbox(
                    state,
                    position=position,
                    schema_version=SchemaVersion(1),
                    message=message,
                    definitions=context_message_registry(),
                ),
                "log_position": position,
            }
        )
    return state


def _registry():
    registry = CommandDefinitionRegistry()
    for definition in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=2)
    ):
        registry.register(definition)
    registry.close()
    return registry


def _admission(state, command_id="admit-native-wait"):
    run = state.run(_RUN_ID)
    lane = pending_lane_from(context_message_registry())
    return Command(
        command_id=CommandId(command_id),
        name=START_STEP,
        data=StartStep(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("native-next-step"),
            seq=state.next_step_seq(),
            attempt=run.attempt,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, run, StepMode.NORMAL, lane
            ),
            wake_message_ids=next_step_wake_message_ids(
                state, run, lane, context_message_registry()
            ),
            message_id=MessageId("native-step-started"),
            occurred_at=_ENABLED_AT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:native-wait"),
            ),
        ),
    )


_CHANNEL_ID = operator_channel_id(_CONTEXT_ID)
_WORK_ITEM_ID = WorkItemId("work-reply-refused")
_GOAL = "await the operator's reply"
_REGISTRATION_ID = MessageId("wait-registered")
_OUTBOUND_ID = MessageId("canonical-outbound-1")
_REFUSAL_ID = MessageId("reply-refused-1")
_ENABLING_ID = MessageId("task-started")
_ENABLED_AT = OccurredAt(2.0)
_CAUSE = inbound_reply_refusal_cause(InboundReplyRefusalReason.CONTROL_COMMAND)


def _runtime_message(
    message_id: MessageId,
    name: MessageName,
    data: BaseModel,
    at: float,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:reply-refused"),
            ),
            at=OccurredAt(at),
        ),
        data=data,
    )


def _wait() -> MessageWorkWait:
    return MessageWorkWait(matches=(MessageMatch(reply_to=_OUTBOUND_ID),))


def _refusal_payload() -> WorkWaitReplyRefused:
    return WorkWaitReplyRefused(
        outbound_message_id=_OUTBOUND_ID,
        owner_context_id=_CONTEXT_ID,
        reason=InboundReplyRefusalReason.CONTROL_COMMAND,
        cause=_CAUSE,
    )


def _work() -> WorkState:
    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_WORK_ITEM_ID,
                context_id=_CONTEXT_ID,
                goal=_GOAL,
                phase=WorkPhase.ACTIVE,
                origin=WorkItemOrigin.AGENT,
                active_wait=WorkWaitRegistration(
                    run_id=_RUN_ID,
                    registration_id=_REGISTRATION_ID,
                    registration_position=LogPosition(1),
                    wait=_wait(),
                ),
            ),
        )
    )


def _state():
    base = _base_state()
    state = base.model_copy(
        update={
            "work": _work(),
            "communication": base.communication.model_copy(update={"messages": ()}),
        }
    )
    refusal = _runtime_message(
        _REFUSAL_ID, WORK_WAIT_REPLY_REFUSED, _refusal_payload(), 1.5
    )
    return _project(state, (refusal,))


def test_the_refusal_fact_reaches_the_waiting_task() -> None:
    state = _state()
    definitions = context_message_registry()
    fact = _runtime_message(
        _REFUSAL_ID,
        WORK_WAIT_REPLY_REFUSED,
        _refusal_payload(),
        1.5,
    )

    assert (
        message_is_inbox_eligible(
            state,
            state.run(_RUN_ID),
            SchemaVersion(1),
            fact,
            definitions,
        )
        is True
    )

    deliveries = tuple(
        delivery for delivery in state.inbox.deliveries if delivery.run_id == _RUN_ID
    )
    assert tuple(delivery.message_id for delivery in deliveries) == (_REFUSAL_ID,)
    assert (
        context_input_wakes(
            state, deliveries[0].message_id, context_message_registry(), run_id=_RUN_ID
        )
        is True
    )
    assert state.communication.messages == ()


def test_start_step_settles_the_wait_as_refused() -> None:
    state = _state()

    committed = _registry().decide(_admission(state), state)

    assert tuple(message.meta.name for message in committed) == (
        WORK_WAIT_RESOLVED,
        CONTEXT_CHANGED,
        STEP_STARTED,
    )
    resolved = next(
        message for message in committed if message.meta.name == WORK_WAIT_RESOLVED
    )
    payload = resolved.data
    assert isinstance(payload, WorkWaitResolved)
    assert payload.wake_reason is WorkWaitWakeReason.REFUSED
    assert payload.resolution_ids == (_REFUSAL_ID,)
    assert payload.registration_id == _REGISTRATION_ID
    work = reduce_work_message(state.work, resolved)
    assert work.require(_WORK_ITEM_ID).active_wait is None
    changed = next(
        message for message in committed if message.meta.name == CONTEXT_CHANGED
    )
    job_changed = changed.data
    assert isinstance(job_changed, ContextChanged)
    wait_lines = tuple(
        line for line in job_changed.lines if isinstance(line, WorkChangeLine)
    )
    assert wait_lines
    assert wait_lines[0].wake_reason is WorkWaitWakeReason.REFUSED
