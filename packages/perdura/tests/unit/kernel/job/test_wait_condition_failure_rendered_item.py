"""What the Agent reads when its wait condition cannot be evaluated.

WAIT-VIEW-004: the item names the wait, the expression, the reason, and that
the wait cannot match until it is registered again. Rendered through the real
presentation and the real guide contribution the production catalog registers,
so a change to either side that stops saying one of those four fails here.
"""

from __future__ import annotations

import json

from perdura.abi.execution.done_when import ConditionRejection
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
    MessageGuideContribution,
    MessagePresentation,
    WorkItemGoalBinding,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.work.condition_failure import (
    MAX_CONDITION_FAILURE_DETAIL_CHARS,
    WORK_WAIT_CONDITION_FAILED_VISIBILITY,
    WorkWaitConditionFailed,
    WorkWaitConditionFailurePresentation,
    bounded_condition_failure_detail,
    work_wait_condition_failed_guide,
)
from perdura.kernel.context.work.messages import WORK_WAIT_CONDITION_FAILED
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
    WorkItemId,
)
from support.rendered_item import render_one_item

_CONTEXT_ID = ContextId("task-condition-failure")
_WORK_ITEM_ID = WorkItemId("work-condition-failure")
_GOAL = "await the operator's approval"
_EXPRESSION = 'message.data.content.text == "approved"'
# The body is rendered as JSON, so the stored expression reaches the Agent
# with its inner quotes escaped. Comparing against the encoding of the stored
# text keeps this a relation between what was persisted and what is read.
_RENDERED_EXPRESSION = json.dumps(_EXPRESSION)[1:-1]
_DETAIL = "error_type=CELEvalError error=no such member"


def _payload() -> WorkWaitConditionFailed:
    return WorkWaitConditionFailed(
        work_item_id=_WORK_ITEM_ID,
        owner_context_id=_CONTEXT_ID,
        registration_id=MessageId("wait-registered"),
        expression=_EXPRESSION,
        rejection=ConditionRejection.EVALUATION_FAILED,
        detail=_DETAIL,
    )


def _message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("condition-failed-1"),
            name=WORK_WAIT_CONDITION_FAILED,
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
        name=WORK_WAIT_CONDITION_FAILED,
        scope=MessageScope.CONTEXT,
        payload=WorkWaitConditionFailed,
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
        presentation=MessagePresentation(
            projector=WorkWaitConditionFailurePresentation()
        ),
        visibility=WORK_WAIT_CONDITION_FAILED_VISIBILITY,
        message=_message(),
        context=_context(goals=goals),
        guide_contributions=(
            (
                MessageGuideContribution(
                    target=WORK_WAIT_CONDITION_FAILED,
                    contributor_id="wait-condition-reregister",
                    contributor=work_wait_condition_failed_guide,
                    injection_rule=(
                        "Runs when a work.wait.condition_failed Message is "
                        "projected to the Task that owns the WorkItem."
                    ),
                ),
                "core.work",
            ),
        ),
    )


def test_the_item_names_the_wait_its_expression_and_why_it_failed() -> None:
    rendered = _rendered(goals=(_goal_binding(),))

    assert _GOAL in rendered
    assert _RENDERED_EXPRESSION in rendered
    assert "meta" in rendered and "gist" in rendered


def test_the_work_item_is_addressed_by_its_goal_never_by_its_identifier() -> None:
    """IDENTIFIER-POLICY-003: the goal is the address the Agent holds."""

    rendered = _rendered(goals=(_goal_binding(),))

    assert str(_WORK_ITEM_ID) not in rendered


def test_an_unbound_work_item_still_renders_the_expression_and_the_reason() -> None:
    """A context that binds no goal loses the address, never the diagnosis."""

    rendered = _rendered(goals=())

    assert _RENDERED_EXPRESSION in rendered


def test_a_long_evaluator_detail_is_bounded_to_one_line() -> None:
    """The evaluator's prose is unbounded; the item the Agent reads is not."""

    bounded = bounded_condition_failure_detail("word\n" * 400)

    assert len(bounded) == MAX_CONDITION_FAILURE_DETAIL_CHARS
    assert bounded.endswith("…")
