"""A Context retains message-action input before any execution exists."""

from helpers.context_definitions import context_commands
from helpers.context_execution import bind_responsible, read_responsible
from helpers.declared_waker_fixtures import project_context_batch
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FireOrdinal,
    MsgActionSpec,
    SubscriptionId,
    TimerAtSource,
    TimerEventValue,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import EventFired, EventSubscriptionRegistered
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)


def test_a_first_event_input_is_retained_and_reserved_by_the_fresh_execution() -> None:
    owner = ContextId("event-owner")
    subscription = EventSubscription(
        filesystem_source=None,
        subscription_id=SubscriptionId("first-event"),
        owner_context_id=owner,
        source=TimerAtSource(fire_at=1),
        action=MsgActionSpec(text="Begin work"),
        origin=EventSubscriptionOrigin.AGENT,
    )
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=owner,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                goal="Observe inputs",
            ),
        )
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test"),
    )
    registration = EventSubscriptionRegistered(
        subscription=subscription, timer_armed=True
    )
    assert "code_goal_revision" not in registration.model_dump(mode="json")
    assert (
        registration.model_copy(update={"code_goal_revision": 0}).model_dump(
            mode="json"
        )["code_goal_revision"]
        == 0
    )
    registered = Message(
        meta=MessageMeta(
            id=MessageId("registered"),
            name=EVENT_SUBSCRIPTION_REGISTERED,
            at=OccurredAt(0),
            source=source,
        ),
        data=registration,
    )
    ordinal = FireOrdinal(1)
    fire = Message(
        meta=MessageMeta(
            id=MessageId("first-fire"),
            name=EVENT_FIRED,
            at=OccurredAt(1),
            source=source,
        ),
        data=EventFired(
            subscription_id=subscription.subscription_id,
            action=subscription.action,
            source=TimerEventValue(
                schedule_id=derive_event_schedule_id(
                    subscription.subscription_id, ordinal
                ),
                fired_at=OccurredAt(1),
                fire_ordinal=ordinal,
            ),
        ),
    )
    retained = project_context_batch(state, (registered, fire))
    (retained_subscription,) = retained.events.subscriptions
    assert "code_goal_revision" not in retained_subscription.model_dump(mode="json")
    assert retained.runs == ()
    assert retained.inbox.deliveries == ()
    (pending,) = retained.conversation_inputs
    assert pending.message_id == fire.meta.id
    assert pending.assigned_run_id is None
    assert retained.inbox.frame(pending.message_id).meta == fire.meta
    # Admission uses the same writer and mailbox fold as all other wakes.
    request = AdmitRun(
        invocation=RunInvocation(
            context_id=owner,
            run_id=RunId("first-execution"),
            operation_id=OperationId("wake"),
            wake_message_id=fire.meta.id,
        ),
        lineage=ContextLineage(nodes=(retained.record,)),
        configuration=resolve_context(ContextLineage(nodes=(retained.record,))),
        responsible=read_responsible(retained),
        message_id=MessageId("admitted"),
        occurred_at=OccurredAt(2),
        source=source,
        system_recovery_ceiling=3,
    )
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == ADMIT_RUN
    )
    admitted = project_context_batch(retained, definition.decision(request, retained))
    (delivery,) = admitted.inbox.deliveries
    assert delivery.message_id == fire.meta.id
    assert delivery.run_id == request.invocation.run_id
    assert admitted.conversation_inputs[0].assigned_run_id == request.invocation.run_id
