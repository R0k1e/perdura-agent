"""Native Run admission and wake contracts for conjunctive Handle waits.

Matrices share the production Context command and presentation registry. Work
belongs to Context; the active wait and each inbox delivery name the Run.
"""

from __future__ import annotations

import pytest
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands, context_message_registry
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FireOrdinal,
    MsgActionSpec,
    SubscriptionId,
    TimerEventValue,
    TimerEverySource,
)
from perdura.abi.tool.handle_ready import HandleReady, WebDownloadIdentity
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.conversation_projection import project_conversation_input
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import (
    EventFired,
    EventState,
    EventSubscriptionRecord,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.messages import WorkWaitResolved
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import (
    MessageMatch,
    MessageWorkWait,
    awaited_handle_wait,
    subscription_handle_wait,
)
from perdura.kernel.context.work.wait_render import render_work_wait
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.admission_wait_facts import admission_wait_messages
from perdura.kernel.run.commands import StartStep
from perdura.kernel.run.definitions import START_STEP
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.inbox_projection import project_run_inbox, resolve_run_delivery
from perdura.kernel.run.messages import STEP_STARTED
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    ScheduleId,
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


def _admission(state, command_id="admit-native-wait", run_id=_RUN_ID):
    run = state.run(run_id)
    lane = pending_lane_from(context_message_registry())
    return Command(
        command_id=CommandId(command_id),
        name=START_STEP,
        data=StartStep(
            context_id=_CONTEXT_ID,
            run_id=run_id,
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
_WORK_ITEM_ID = WorkItemId("work-1")
_REGISTRATION_ID = MessageId("wait-registered")
_ENABLING_ID = MessageId("run-started")
_ENABLED_AT = OccurredAt(2.0)
_AWAITED = tuple(OperationId(f"op-{index}") for index in range(3))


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
                component_id=RuntimeComponentId("test:wait-covers-every-handle"),
            ),
            at=OccurredAt(at),
        ),
        data=data,
    )


def _handle_ready(
    operation_id: OperationId,
    *,
    status: OperationOutcome = OperationOutcome.SUCCEEDED,
    owner: RunId = _RUN_ID,
) -> Message:
    return _runtime_message(
        MessageId(f"ready-{operation_id}"),
        HANDLE_READY,
        HandleReady(
            context_id=_CONTEXT_ID,
            operation_id=operation_id,
            owner_run_id=owner,
            identity=WebDownloadIdentity(
                download_id=str(operation_id),
                url=f"https://example.invalid/{operation_id}",
            ),
            operation="web.download",
            status=status,
        ),
        3.0,
    )


def _wait(*, awaited: tuple[OperationId, ...] = _AWAITED):
    return awaited_handle_wait(
        tuple(
            (
                operation_id,
                WebDownloadIdentity(
                    download_id=str(operation_id),
                    url=f"https://example.invalid/{operation_id}",
                ),
            )
            for operation_id in awaited
        )
    )


def _work(*, awaited: tuple[OperationId, ...] = _AWAITED) -> WorkState:
    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_WORK_ITEM_ID,
                context_id=_CONTEXT_ID,
                goal="download every page",
                phase=WorkPhase.ACTIVE,
                origin=WorkItemOrigin.AGENT,
                active_wait=WorkWaitRegistration(
                    run_id=_RUN_ID,
                    registration_id=_REGISTRATION_ID,
                    registration_position=LogPosition(1),
                    wait=_wait(awaited=awaited),
                ),
            ),
        )
    )


# --------------------------------------------------------------------------
# The resolution half: one wait, every Handle.
# --------------------------------------------------------------------------


def _state(landed):
    state = _base_state().model_copy(update={"work": _work()})
    return _project(state, landed)


def _resolved_wait(messages: tuple[Message, ...]) -> WorkWaitResolved:
    (resolved,) = admission_wait_messages(messages[-1])
    assert isinstance(resolved.data, WorkWaitResolved)
    return resolved.data


def test_a_wait_resolves_once_when_every_awaited_handle_has_landed() -> None:
    state = _state(tuple(_handle_ready(op) for op in _AWAITED))

    committed = _registry().decide(_admission(state), state)

    assert tuple(message.meta.name for message in observations(committed)) == (
        CONTEXT_CHANGED,
        STEP_STARTED,
    )
    resolved = _resolved_wait(committed)
    # The fact names the whole assignment, in the wait's own declaration order,
    # so a reader can answer why it resolved rather than only that it did.
    assert resolved.resolution_ids == tuple(
        MessageId(f"ready-{operation_id}") for operation_id in _AWAITED
    )


def test_a_partly_arrived_wait_resolves_nothing_and_still_starts_the_step() -> None:
    state = _state(tuple(_handle_ready(op) for op in _AWAITED[:2]))

    committed = _registry().decide(_admission(state), state)

    # Two of three: the wait is conjunctive, so it stays registered and the
    # Step starts carrying what did arrive.
    assert tuple(message.meta.name for message in committed) == (STEP_STARTED,)


def test_a_message_an_earlier_step_consumed_still_counts_toward_the_wait() -> None:
    """Partial progress survives a Step boundary without being stored anywhere.

    The first two readiness facts are consumed by an earlier Step. Nothing
    records "2 of 3 arrived"; the planner recomputes it from committed
    deliveries, which is why it has to see consumed ones at all.
    """

    state = _state(tuple(_handle_ready(op) for op in _AWAITED))
    consumed_ids = frozenset(
        MessageId(f"ready-{operation_id}") for operation_id in _AWAITED[:2]
    )
    inbox = state.inbox
    state = state.model_copy(
        update={
            "inbox": inbox.model_copy(
                update={
                    "deliveries": tuple(
                        delivery.model_copy(
                            update={"phase": RunInboxDeliveryPhase.CONSUMED}
                        )
                        if delivery.message_id in consumed_ids
                        else delivery
                        for delivery in inbox.deliveries
                    )
                }
            )
        }
    )

    committed = _registry().decide(_admission(state), state)

    resolved = _resolved_wait(committed)
    assert resolved.resolution_ids == tuple(
        MessageId(f"ready-{operation_id}") for operation_id in _AWAITED
    )


def test_one_message_cannot_satisfy_two_matches_of_the_same_wait() -> None:
    """Overlapping arms require two facts even when both accept the first."""

    landed = (_handle_ready(_AWAITED[0]),)
    state = _state(landed)
    original = state.work.items[0]
    registration = original.active_wait
    assert registration is not None
    overlapping = MessageWorkWait(
        matches=(
            MessageMatch(
                cel_condition=CelCondition(
                    expression='message.gist.operation_id == "op-0"'
                )
            ),
            MessageMatch(
                cel_condition=CelCondition(
                    expression='message.meta.name == "handle.ready"'
                )
            ),
        )
    )
    item = original.model_copy(
        update={"active_wait": registration.model_copy(update={"wait": overlapping})}
    )
    state = state.model_copy(update={"work": WorkState(items=(item,))})
    committed = _registry().decide(_admission(state), state)
    assert tuple(message.meta.name for message in committed) == (STEP_STARTED,)

    complete = _project(state, (_handle_ready(_AWAITED[1]),))
    settled = _registry().decide(_admission(complete), complete)
    resolved = _resolved_wait(settled)
    assert resolved.resolution_ids == (MessageId("ready-op-0"), MessageId("ready-op-1"))


# --------------------------------------------------------------------------
# The wake half: the one that delivers the speed-up.
# --------------------------------------------------------------------------


def _wake_eligible(
    state: ContextState, message: Message, run_id: RunId = _RUN_ID
) -> bool:
    admission = resolve_run_delivery(
        state,
        state.run(run_id),
        SchemaVersion(1),
        message,
        context_message_registry(),
    )
    assert admission is not None, "a handle.ready must always reach its owner"
    delivered = _project(state, (message,))
    return context_input_wakes(
        delivered, message.meta.id, context_message_registry(), run_id=run_id
    )


def test_an_unfinished_wait_absorbs_its_handles_without_waking_the_task() -> None:
    """The measured defect: N Handles used to cost N inference Steps."""

    state = _state(())

    assert _wake_eligible(state, _handle_ready(_AWAITED[0])) is False
    assert _wake_eligible(state, _handle_ready(_AWAITED[1])) is False


def test_the_last_handle_to_land_wakes_the_task() -> None:
    state = _state(tuple(_handle_ready(op) for op in _AWAITED[:2]))

    # Two are already committed; the third completes the wait, so the Task
    # wakes exactly once for the whole batch.
    assert _wake_eligible(state, _handle_ready(_AWAITED[2])) is True


def test_a_handle_that_did_not_succeed_wakes_the_task_at_once() -> None:
    """An unsatisfiable wait is finished, not waiting.

    Without this the Agent would learn about the failure only when the deadline
    burned down -- the same cost this change exists to remove, in a slower
    form.
    """

    state = _state(())

    assert (
        _wake_eligible(
            state,
            _handle_ready(_AWAITED[0], status=OperationOutcome.FAILED),
        )
        is True
    )


def test_a_suppressed_handle_ready_is_still_delivered_to_its_owner() -> None:
    """Only the wake is narrowed; the Agent loses no information.

    The suppressed readiness enters the inbox and is rendered on the next Step
    the Task runs for any reason, which is the distinction `WakeNever`'s own
    docstring draws between a delivery and a wake.
    """

    state = _state(())
    arriving = _handle_ready(_AWAITED[0])

    admission = resolve_run_delivery(
        state,
        state.run(_RUN_ID),
        SchemaVersion(1),
        arriving,
        context_message_registry(),
    )

    assert admission is not None

    delivered = _project(state, (arriving,))
    delivery = next(
        delivery
        for delivery in delivered.inbox.deliveries
        if delivery.message_id == arriving.meta.id
    )
    assert delivery.run_id == _RUN_ID
    assert (
        context_input_wakes(
            delivered, arriving.meta.id, context_message_registry(), run_id=_RUN_ID
        )
        is False
    )
    assert delivered.inbox.frame(arriving.meta.id).meta == arriving.meta


def test_a_handle_ready_no_wait_covers_wakes_the_task_as_before() -> None:
    state = _state(())
    unrelated = _handle_ready(OperationId("op-unrelated"))

    assert _wake_eligible(state, unrelated) is True


def test_narrowing_this_wake_does_not_deafen_the_task() -> None:
    """Every other WakeAlways Message still wakes a Task holding an open wait.

    "We narrowed one wake" and "we made the Task deaf" have the same shape at
    the point of the edit, so the difference is stated rather than implied.
    """

    state = _state(())
    inbound = Message(
        meta=MessageMeta(
            id=MessageId("inbound-1"),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:wait-covers-every-handle"),
            ),
            at=OccurredAt(4.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=_CHANNEL_ID,
            sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="stop"),
            attachments=(),
        ),
    )
    member_state = state.model_copy(
        update={
            "communication": state.communication.model_copy(
                update={
                    "memberships": (
                        ChannelMembership(
                            channel_id=_CHANNEL_ID,
                            endpoint_id=context_endpoint_id(_CONTEXT_ID),
                        ),
                    ),
                    "messages": (
                        PostedCommunicationMessage(
                            origin=None,
                            message_id=MessageId("inbound-1"),
                            channel_id=_CHANNEL_ID,
                            sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
                            content=TextMessageContent(
                                kind=MessageContentKind.TEXT, text="stop"
                            ),
                            attachments=(),
                            reply_to=None,
                            occurred_at=OccurredAt(4.0),
                        ),
                    ),
                }
            )
        }
    )

    admission = resolve_run_delivery(
        member_state,
        state.run(_RUN_ID),
        SchemaVersion(1),
        inbound,
        context_message_registry(),
    )

    assert admission is not None
    assert _wake_eligible(member_state, inbound) is True


def test_a_conjunctive_wait_renders_its_arity_not_sixteen_expressions() -> None:
    """The display line answers "how many am I still waiting on", not "how".

    Sixteen awaited downloads are sixteen CEL strings differing only in an
    operation id. Rendering them would bury the one fact an Agent reads this
    line for. Identity-based waits show their arity rather than generated CEL.
    """

    many = _wait(awaited=tuple(OperationId(f"op-{index}") for index in range(16)))
    one = _wait(awaited=(_AWAITED[0],))

    rendered_many = render_work_wait(many, user_timezone=None)
    rendered_one = render_work_wait(one, user_timezone=None)

    assert "16" in rendered_many
    assert rendered_many != rendered_one
    for rendered in (rendered_many, rendered_one):
        assert "web_download" in rendered
        assert "operation_id" not in rendered
        assert "cel_condition" not in rendered


def test_a_second_work_item_awaiting_the_same_handle_can_still_be_woken() -> None:
    """Two waits can cover one readiness; the one that is finished decides.

    Suppressing on the first covering wait would park a Task that had something
    to do. A missed wake is a stall; an extra wake is only the behaviour this
    narrowing replaced, so the tie goes to waking.
    """

    state = _state(())
    open_item = state.work.items[0]
    finished_item = open_item.model_copy(
        update={
            "work_item_id": WorkItemId("work-2"),
            "goal": "await just the first page",
            "active_wait": WorkWaitRegistration(
                run_id=_RUN_ID,
                registration_id=MessageId("wait-registered-2"),
                registration_position=LogPosition(1),
                wait=_wait(awaited=(_AWAITED[0],)),
            ),
        }
    )
    both = state.model_copy(
        update={
            "work": WorkState(items=(open_item, finished_item)),
        }
    )

    # op-0 leaves the three-match wait still going, but completes the
    # single-match one, so the Task wakes.
    assert _wake_eligible(both, _handle_ready(_AWAITED[0])) is True
    # op-1 belongs only to the still-going wait, so it stays quiet.
    assert _wake_eligible(both, _handle_ready(_AWAITED[1])) is False


@pytest.mark.parametrize("new_execution", (False, True))
def test_a_subscription_collection_delivers_each_fire_and_wakes_only_when_complete(
    new_execution,
) -> None:
    subscriptions = tuple(
        EventSubscriptionRecord(
            subscription=EventSubscription(
                subscription_id=SubscriptionId(name),
                owner_context_id=_CONTEXT_ID,
                source=TimerEverySource(seconds=10, max_fires=2),
                action=MsgActionSpec(text=name),
                origin=EventSubscriptionOrigin.AGENT,
                filesystem_source=None,
            ),
            registered_message_id=MessageId("registered-" + name),
        )
        for name in ("first", "last")
    )
    work = _work()
    item = work.items[0]
    registration = item.active_wait
    assert registration is not None
    wait = subscription_handle_wait(
        tuple(
            (str(record.subscription.subscription_id), None) for record in subscriptions
        )
    )
    item = item.model_copy(
        update={"active_wait": registration.model_copy(update={"wait": wait})}
    )
    state = _base_state().model_copy(
        update={
            "events": EventState(subscriptions=subscriptions),
            "work": WorkState(items=(item,)),
        }
    )
    fires = tuple(
        _runtime_message(
            MessageId("fire-" + str(record.subscription.subscription_id)),
            EVENT_FIRED,
            EventFired(
                subscription_id=record.subscription.subscription_id,
                source=TimerEventValue(
                    schedule_id=ScheduleId(
                        "timer-" + str(record.subscription.subscription_id)
                    ),
                    fired_at=OccurredAt(10),
                    fire_ordinal=FireOrdinal(1),
                ),
                action=record.subscription.action,
            ),
            10,
        )
        for record in subscriptions
    )
    wake_run_id = _RUN_ID
    if new_execution:
        previous = state.run(_RUN_ID)
        wake_run_id = RunId("run-next")
        following = previous.model_copy(
            update={
                "invocation": previous.invocation.model_copy(
                    update={
                        "run_id": wake_run_id,
                        "operation_id": OperationId("invoke-next"),
                    }
                )
            }
        )
        state = state.model_copy(
            update={
                "runs": (
                    previous.model_copy(update={"phase": RunPhase.WAITING}),
                    following,
                )
            }
        )
    assert _wake_eligible(state, fires[0], wake_run_id) is False
    first_input = project_conversation_input(
        state,
        position=LogPosition(2),
        message=fires[0],
        definitions=context_message_registry(),
    )
    assert len(first_input.conversation_inputs) == len(state.conversation_inputs) + 1
    assert first_input.conversation_inputs[-1].message_id == fires[0].meta.id
    partial = _project(state, (fires[0],))
    assert _wake_eligible(partial, fires[1], wake_run_id) is True
    last_input = project_conversation_input(
        partial,
        position=LogPosition(3),
        message=fires[1],
        definitions=context_message_registry(),
    )
    assert len(last_input.conversation_inputs) == len(partial.conversation_inputs) + 1
    complete = _project(partial, (fires[1],))
    committed = _registry().decide(_admission(complete, run_id=wake_run_id), complete)
    resolved = _resolved_wait(committed)
    assert resolved.resolution_ids == tuple(message.meta.id for message in fires)
