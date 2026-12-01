"""Native admission reports an unevaluable wait condition once.

The deliberately stale expression remains invalid against the Agent-visible
{meta, gist} binding. Production presentation and owner visibility decide which
candidates can fail and which Run receives the resulting fact.
"""

from __future__ import annotations

from helpers.context_definitions import context_commands, context_message_registry
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.execution.done_when import CelCondition, ConditionRejection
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
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.condition_failure import WorkWaitConditionFailed
from perdura.kernel.context.work.messages import (
    WORK_WAIT_CONDITION_FAILED,
    reduce_work_message,
)
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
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
    ContextId,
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
_WORK_ITEM_ID = WorkItemId("work-condition-failure")
_GOAL = "await the operator's approval"
_REGISTRATION_ID = MessageId("wait-registered")
_FIRST_CANDIDATE_ID = MessageId("posted-1")
_SECOND_CANDIDATE_ID = MessageId("posted-2")
_ENABLING_ID = MessageId("run-started")
_ENABLED_AT = OccurredAt(2.0)
# The shape an Agent wrote before a condition read the mailbox item: `data` is
# not a member of the binding, so the evaluator fails on every candidate.
_STALE_EXPRESSION = 'message.data.content.text == "approved"'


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
                component_id=RuntimeComponentId("test:condition-failure"),
            ),
            at=OccurredAt(at),
        ),
        data=data,
    )


def _wait() -> MessageWorkWait:
    return MessageWorkWait(
        matches=(
            MessageMatch(cel_condition=CelCondition(expression=_STALE_EXPRESSION)),
        )
    )


def _posted(message_id: MessageId, text: str, at: float) -> Message:
    return _runtime_message(
        message_id,
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=_CHANNEL_ID,
            sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=(),
        ),
        at,
    )


def _work(*, already_reported: bool) -> WorkState:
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
                    condition_failure_reported=already_reported,
                ),
            ),
        )
    )


def _condition_failed(committed: tuple[Message, ...]) -> WorkWaitConditionFailed:
    failures = tuple(
        message
        for message in committed
        if message.meta.name == WORK_WAIT_CONDITION_FAILED
    )
    assert len(failures) == 1
    payload = failures[0].data
    assert isinstance(payload, WorkWaitConditionFailed)
    return payload


def _state(*, candidates, already_reported=False):
    state = _base_state().model_copy(
        update={"work": _work(already_reported=already_reported)}
    )
    posted = tuple(
        _posted(message_id, "approved", 1.5 + index)
        for index, message_id in enumerate(candidates)
    )
    communication = state.communication.model_copy(
        update={
            "messages": tuple(
                PostedCommunicationMessage(
                    origin=None,
                    message_id=message.meta.id,
                    channel_id=_CHANNEL_ID,
                    sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="approved"
                    ),
                    attachments=(),
                    reply_to=None,
                    occurred_at=message.meta.at,
                )
                for message in posted
            )
        }
    )
    return _project(state.model_copy(update={"communication": communication}), posted)


def test_an_unevaluable_condition_commits_one_fact_naming_its_expression() -> None:
    """The one item the Agent gets instead of an unexplained silent wait."""

    state = _state(candidates=(_FIRST_CANDIDATE_ID,))

    committed = _registry().decide(_admission(state), state)

    assert tuple(message.meta.name for message in committed) == (
        WORK_WAIT_CONDITION_FAILED,
        STEP_STARTED,
    )
    payload = _condition_failed(committed)
    assert payload.expression == _STALE_EXPRESSION
    assert payload.registration_id == _REGISTRATION_ID
    assert payload.work_item_id == _WORK_ITEM_ID
    assert payload.owner_context_id == _CONTEXT_ID
    assert payload.rejection is ConditionRejection.EVALUATION_FAILED
    assert payload.detail


def test_the_fact_reaches_the_task_that_owns_the_waiting_work_item() -> None:
    """The audience is decided by the registered declaration, not by this test."""

    state = _state(candidates=(_FIRST_CANDIDATE_ID,))
    definitions = context_message_registry()

    committed = _registry().decide(_admission(state), state)
    fact = next(
        message
        for message in committed
        if message.meta.name == WORK_WAIT_CONDITION_FAILED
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

    foreign = fact.model_copy(
        update={
            "data": fact.data.model_copy(
                update={"owner_context_id": ContextId("foreign-context")}
            )
        }
    )
    assert (
        message_is_inbox_eligible(
            state, state.run(_RUN_ID), SchemaVersion(1), foreign, definitions
        )
        is False
    )
    delivered = _project(state, (fact,))
    assert any(
        delivery.message_id == fact.meta.id and delivery.run_id == _RUN_ID
        for delivery in delivered.inbox.deliveries
    )


def test_the_registration_is_untouched_and_only_records_that_it_reported() -> None:
    """The wait still holds: same matches, same registration, still active."""

    state = _state(candidates=(_FIRST_CANDIDATE_ID,))
    committed = _registry().decide(_admission(state), state)
    fact = next(
        message
        for message in committed
        if message.meta.name == WORK_WAIT_CONDITION_FAILED
    )

    work = reduce_work_message(state.work, fact)

    registration = work.require(_WORK_ITEM_ID).active_wait
    assert registration is not None
    assert registration.registration_id == _REGISTRATION_ID
    assert registration.wait == _wait()
    assert registration.registration_position == LogPosition(1)
    original = state.work.require(_WORK_ITEM_ID).active_wait
    assert original is not None
    assert registration == original.model_copy(
        update={"condition_failure_reported": True}
    )
    assert registration.condition_failure_reported is True
    assert work.require(_WORK_ITEM_ID).phase is WorkPhase.ACTIVE


def test_a_second_failing_candidate_produces_no_second_item() -> None:
    """One item per registration, however many candidates fail against it."""

    state = _state(candidates=(_FIRST_CANDIDATE_ID,))
    first = _registry().decide(_admission(state), state)
    fact = next(
        message for message in first if message.meta.name == WORK_WAIT_CONDITION_FAILED
    )
    reported = _state(
        candidates=(_FIRST_CANDIDATE_ID, _SECOND_CANDIDATE_ID)
    ).model_copy(update={"work": reduce_work_message(state.work, fact)})

    committed = _registry().decide(_admission(reported, "admit-second"), reported)

    assert tuple(message.meta.name for message in committed) == (STEP_STARTED,)


def test_two_failing_candidates_in_one_pass_still_produce_one_item() -> None:
    """The first failure in candidate order is reported; the rest are not."""

    state = _state(candidates=(_FIRST_CANDIDATE_ID, _SECOND_CANDIDATE_ID))

    committed = _registry().decide(_admission(state), state)

    assert tuple(message.meta.name for message in committed) == (
        WORK_WAIT_CONDITION_FAILED,
        STEP_STARTED,
    )
    fact = next(
        message
        for message in committed
        if message.meta.name == WORK_WAIT_CONDITION_FAILED
    )
    assert fact.meta.caused_by == _FIRST_CANDIDATE_ID


def test_re_deciding_the_same_admission_mints_the_same_identities() -> None:
    """The batch is committed under one Command identity, so a retry repeats it."""

    state = _state(candidates=(_FIRST_CANDIDATE_ID,))
    registry = _registry()

    first = registry.decide(_admission(state), state)
    second = registry.decide(_admission(state), state)

    identities = tuple(message.meta.id for message in first)
    assert identities == tuple(message.meta.id for message in second)
    assert len(frozenset(identities)) == len(identities)
