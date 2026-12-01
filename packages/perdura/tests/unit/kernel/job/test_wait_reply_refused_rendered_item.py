"""What the Agent reads when an inbound reply to its wait is refused.

The item names the outbound message and the producer-stated cause. Rendered
through the real presentation the production catalog registers.
"""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MessagePresentation,
    WorkItemGoalBinding,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.work.messages import WORK_WAIT_REPLY_REFUSED
from perdura.kernel.context.work.reply_refusal import (
    WORK_WAIT_REPLY_REFUSED_VISIBILITY,
    InboundReplyRefusalReason,
    WorkWaitReplyRefused,
    WorkWaitReplyRefusedPresentation,
    inbound_reply_refusal_cause,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
    WorkItemId,
)
from support.rendered_item import render_one_item

_CONTEXT_ID = ContextId("task-reply-refused")
_WORK_ITEM_ID = WorkItemId("work-reply-refused")
_GOAL = "await the operator's reply"
_OUTBOUND_ID = MessageId("canonical-outbound-1")
_CAUSE = inbound_reply_refusal_cause(InboundReplyRefusalReason.CONTROL_COMMAND)


def _payload() -> WorkWaitReplyRefused:
    return WorkWaitReplyRefused(
        outbound_message_id=_OUTBOUND_ID,
        owner_context_id=_CONTEXT_ID,
        reason=InboundReplyRefusalReason.CONTROL_COMMAND,
        cause=_CAUSE,
    )


def _message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("reply-refused-1"),
            name=WORK_WAIT_REPLY_REFUSED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:work"),
            ),
            at=OccurredAt(12.0),
        ),
        data=_payload(),
    )


def _definition() -> MessageDefinition:
    return MessageDefinition(
        name=WORK_WAIT_REPLY_REFUSED,
        scope=MessageScope.CONTEXT,
        payload=WorkWaitReplyRefused,
        schema_version=SchemaVersion(1),
        reducer=lambda state, message: state,
    )


def _context(*, goals: tuple[WorkItemGoalBinding, ...]) -> AgentViewContext:
    return AgentViewContext(
        viewer_endpoint_id=context_endpoint_id(str(_CONTEXT_ID)),
        work_item_goals=goals,
    )


def _goal_binding() -> WorkItemGoalBinding:
    return WorkItemGoalBinding(
        work_item_id=str(_WORK_ITEM_ID),
        goal=_GOAL,
        context_id=str(_CONTEXT_ID),
        is_open=True,
    )


def _rendered(*, goals: tuple[WorkItemGoalBinding, ...]) -> str:
    return render_one_item(
        definition=_definition(),
        presentation=MessagePresentation(projector=WorkWaitReplyRefusedPresentation()),
        visibility=WORK_WAIT_REPLY_REFUSED_VISIBILITY,
        message=_message(),
        context=_context(goals=goals),
        guide_contributions=(),
    )


def test_the_item_names_the_outbound_message_and_the_cause() -> None:
    rendered = _rendered(goals=(_goal_binding(),))

    assert str(_OUTBOUND_ID) in rendered
    assert _CAUSE in rendered
    assert InboundReplyRefusalReason.CONTROL_COMMAND.value in rendered


def test_the_item_does_not_address_the_work_item_by_identifier() -> None:
    rendered = _rendered(goals=(_goal_binding(),))

    assert str(_WORK_ITEM_ID) not in rendered
