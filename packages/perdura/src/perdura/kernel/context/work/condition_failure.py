"""The one fact that tells a Task its wait condition cannot be evaluated.

A `cel_condition` is evaluated over the Agent-visible message, `{meta, gist}`
(WAIT-VIEW-001). An expression that reads anything else -- a wait persisted
before that binding existed, written over `message.data` -- fails on every
candidate, so the wait never matches and the Task waits to its deadline. Until
this fact existed the only record was a host warning and a span, which no
Agent reads (WAIT-VIEW-004).

One fact per wait registration, never one per candidate: its reducer sets
`WorkWaitRegistration.condition_failure_reported`, and the planner emits it
only while that bit is unset. A registration persisted before the bit existed
reads as not yet reported, which is exactly the wait this fact exists for.

The fact is its own mailbox item rather than a `job.changed` line: a line
carries a transition, a goal and a wake reason (`WorkChangeLine`), and has
nowhere to put an expression or the reason it failed.
"""

from __future__ import annotations

from typing import assert_never

from perdura.abi.execution.done_when import (
    MAX_CONDITION_UTF8_BYTES,
    CelConditionFailure,
    ConditionRejection,
)
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnerContextAudience,
    WakeAlways,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import CommandId, ContextId, MessageId, WorkItemId
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, Field

# The developer detail a CEL boundary failure carries is unbounded prose from
# the evaluator. The Agent reads it inside one sentence of a mailbox item, so
# it is normalized to one line and cut here rather than wherever it is read.
MAX_CONDITION_FAILURE_DETAIL_CHARS = 200


class WorkWaitConditionFailed(BaseModel):
    """Fact: a registered wait's condition could not be evaluated.

    Never resolves, withdraws or otherwise touches the registration it names:
    the wait stays exactly as registered, still able to resolve against a
    candidate it can be evaluated against, and still bounded by its own
    deadline. The only state this fact writes is the `condition_failure_
    reported` bit that stops a second item for the same registration.

    `owner_task_id` is the Task that owns the WorkItem, carried here because
    that is the Task this item is for; `OwnerTaskAudience` reads exactly this
    field, the same way `handle.ready` states its Handle's owner.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    owner_context_id: ContextId
    registration_id: MessageId
    expression: str = Field(min_length=1, max_length=MAX_CONDITION_UTF8_BYTES)
    rejection: ConditionRejection
    detail: str = Field(max_length=MAX_CONDITION_FAILURE_DETAIL_CHARS)


def bounded_condition_failure_detail(detail: str) -> str:
    """Normalize one evaluator detail to a single bounded line."""

    normalized = " ".join(detail.split())
    return clip_cell(normalized, MAX_CONDITION_FAILURE_DETAIL_CHARS)


def condition_failure_payload(
    *,
    work_item_id: WorkItemId,
    owner_context_id: ContextId,
    registration_id: MessageId,
    expression: str,
    failure: CelConditionFailure,
) -> WorkWaitConditionFailed:
    """Build the fact one normalized CEL boundary failure states."""

    return WorkWaitConditionFailed(
        work_item_id=work_item_id,
        owner_context_id=owner_context_id,
        registration_id=registration_id,
        expression=expression,
        rejection=failure.reason,
        detail=bounded_condition_failure_detail(failure.detail),
    )


def derive_work_wait_condition_failure_command_id(
    registration_id: MessageId,
) -> CommandId:
    """Derive the command identity reporting one registration's failure.

    Takes only the registration, like a withdrawal does: at most one such
    fact is ever committed for a registration, so a retry of the admission
    that mints it derives the same Message id rather than a second item.
    """

    return CommandId(
        derive_intent_digest(
            "work-wait-condition-failure",
            str(registration_id),
        )
    )


def _rejection_clause(rejection: ConditionRejection) -> str:
    """What went wrong, in the reader's own terms rather than the evaluator's."""

    match rejection:
        case ConditionRejection.EMPTY:
            return "the stored expression is blank"
        case ConditionRejection.TOO_LARGE:
            return "the stored expression is larger than this runtime evaluates"
        case ConditionRejection.TOO_COMPLEX:
            return "the stored expression is deeper than this runtime evaluates"
        case ConditionRejection.INVALID_SYNTAX:
            return "the stored expression is not a valid CEL expression"
        case ConditionRejection.CONSTANT_EXPRESSION:
            return "the stored expression never reads the message"
        case ConditionRejection.REQUIRED_NAME_MISSING:
            return "the stored expression reads a name this runtime does not bind"
        case ConditionRejection.BINDING_INVALID:
            return "the message could not be bound for the stored expression"
        case ConditionRejection.EVALUATION_FAILED:
            return (
                "it failed while reading the message, which carries meta and "
                "gist and no other member"
            )
        case ConditionRejection.NON_BOOLEAN_RESULT:
            return "it produced a value that is neither true nor false"
        case _:  # pragma: no cover - the enum is closed
            assert_never(rejection)


def condition_failure_reason(payload: WorkWaitConditionFailed) -> str:
    """The one sentence this item states about why the wait matches nothing."""

    return (
        "This wait's condition was evaluated against a message this Context was "
        f"shown and {_rejection_clause(payload.rejection)} ({payload.detail}). "
        "The registration is untouched and matches no message until it is "
        "registered again."
    )


class WorkWaitConditionFailureProjection(BaseModel):
    """The Agent-visible shape of one unevaluable wait condition.

    `goal` addresses the WorkItem the way every Agent-visible Work text does,
    resolved from the view context rather than stated as a `work_item_id` the
    Agent holds no address for (IDENTIFIER-POLICY-003). The registration id is
    not visible for the same reason: the Agent reaches its wait through the
    WorkItem Handle bound under a public name.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str
    expression: str
    reason: str


class WorkWaitConditionFailurePresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=WorkWaitConditionFailed,
            location="job.work.condition_failed.projection",
        )
        goals = {
            binding.work_item_id: binding.goal for binding in context.work_item_goals
        }
        projection = WorkWaitConditionFailureProjection(
            goal=goals.get(str(payload.work_item_id), ""),
            expression=payload.expression,
            reason=condition_failure_reason(payload),
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


def work_wait_condition_failed_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """The one pair of calls this fact determines: withdraw, then register again.

    A held wait is exactly the state a second `wait` registration is refused
    in (`wait_decisions.py`), so the call that repairs this one is `withdraw`
    and then `wait` -- the same pair a fired deadline's guide offers for a
    wait that is still held. The item's own body already says why the
    condition failed; the guide adds only the repair.
    """

    del context
    if not isinstance(message.data, WorkWaitConditionFailed):
        return ()
    return (
        "The wait condition could not be evaluated. You can cancel the WorkItem, "
        "or withdraw its wait with item.withdraw() and register a corrected wait.",
    )


WORK_WAIT_CONDITION_FAILED_VISIBILITY = MessageVisibility(
    audience=OwnerContextAudience(field="owner_context_id"),
    wake=WakeAlways(),
)


__all__ = [
    "MAX_CONDITION_FAILURE_DETAIL_CHARS",
    "WORK_WAIT_CONDITION_FAILED_VISIBILITY",
    "WorkWaitConditionFailed",
    "WorkWaitConditionFailurePresentation",
    "WorkWaitConditionFailureProjection",
    "bounded_condition_failure_detail",
    "condition_failure_payload",
    "condition_failure_reason",
    "derive_work_wait_condition_failure_command_id",
    "work_wait_condition_failed_guide",
]
