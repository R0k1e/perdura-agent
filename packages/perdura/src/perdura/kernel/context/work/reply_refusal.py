"""The waiter-facing fact for an inbound IM reply ingress refused.

A Task waiting on a ReplyAnchor settles only when a later
``communication.message_posted`` matches, or a deadline fires. An inbound
reply can be refused before any Message is posted: the waiter then has no
match and no timeout. This fact is what that Task reads, and the planner
settles the wait as ``wake_reason=refused`` from it. It is not a synthetic
matching Message.
"""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
    MessagePresentation,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnerContextAudience,
    WakeAlways,
)
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    ScheduleCancelReason,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import decide_cancel_schedule
from perdura.kernel.context.work.models import WorkState, WorkWaitResolved
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.state import WorkTransitionError, item_for_registration
from perdura.kernel.context.work.wait import MessageWorkWait, WorkWaitWakeReason
from perdura.kernel.context.work.wait_decisions import (
    ResolveWaitDecision,
    pending_work_deadline,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, Field

WORK_WAIT_REPLY_REFUSED = parse_message_name("work.wait.reply_refused")

# One bound on the producer sentence the Agent reads, the same bound
# every cause that is not ``upstream_error_text`` keeps.
MAX_REPLY_REFUSAL_CAUSE_CHARS = 200


@unique
class InboundReplyRefusalReason(StrEnum):
    """Closed token ``ingress_rejection_reason`` already returns, plus ingest."""

    SELF_AUTHORED = "self_authored"
    CONTROL_COMMAND = "control_command"
    INGEST_FAILED = "ingest_failed"


class WorkWaitReplyRefused(BaseModel):
    """Fact: an inbound reply to a waited-on outbound message was refused.

    Writes no WorkItem state. Settlement is ``WorkWaitResolved`` with
    ``wake_reason=refused``, planned from this fact in the inbox. Visibility
    is the Task that owns the wait; one fact per waiting owner Task.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    outbound_message_id: MessageId
    owner_context_id: ContextId
    reason: InboundReplyRefusalReason
    cause: str = Field(min_length=1, max_length=MAX_REPLY_REFUSAL_CAUSE_CHARS)


class RecordInboundReplyRefusal(BaseModel):
    """Command: mint the waiter-facing refusal fact for one owner Task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outbound_message_id: MessageId
    owner_context_id: ContextId
    reason: InboundReplyRefusalReason
    cause: str = Field(min_length=1, max_length=MAX_REPLY_REFUSAL_CAUSE_CHARS)
    message_id: MessageId
    occurred_at: OccurredAt


class WorkWaitReplyRefusedProjection(BaseModel):
    """The Agent-visible shape of one refused inbound reply."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outbound_message_id: str
    reason: InboundReplyRefusalReason
    cause: str


def bounded_reply_refusal_cause(cause: str) -> str:
    """Normalize one producer sentence to a single bounded line."""

    normalized = " ".join(cause.split())
    return clip_cell(normalized, MAX_REPLY_REFUSAL_CAUSE_CHARS)


def inbound_reply_refusal_cause(reason: str) -> str:
    """The one sentence a policy refusal of a waited-on reply states."""

    if reason == InboundReplyRefusalReason.CONTROL_COMMAND:
        sentence = (
            "The inbound reply was refused because it is a control command "
            "(its text starts with /)."
        )
    elif reason == InboundReplyRefusalReason.SELF_AUTHORED:
        sentence = "The inbound reply was refused because it is self-authored."
    else:
        sentence = f"The inbound reply was refused ({reason})."
    return bounded_reply_refusal_cause(sentence)


def ingest_failure_cause(error: BaseException) -> str:
    """The one sentence an ingest failure of a waited-on reply states."""

    detail = str(error).strip() or type(error).__qualname__
    sentence = (
        "The inbound reply could not be ingested "
        f"({type(error).__qualname__}): {detail}"
    )
    return bounded_reply_refusal_cause(sentence)


def inbound_reply_refusal_reason(reason: str) -> InboundReplyRefusalReason:
    """Map a policy token or any other ingest failure onto the closed set."""

    try:
        return InboundReplyRefusalReason(reason)
    except ValueError:
        return InboundReplyRefusalReason.INGEST_FAILED


def waiting_owner_context_ids(
    work: WorkState,
    outbound_message_id: MessageId,
) -> tuple[ContextId, ...]:
    """Owner Tasks that currently hold a Message wait on this outbound id."""

    owners: list[ContextId] = []
    seen: set[ContextId] = set()
    for item in work.items:
        registration = item.active_wait
        if registration is None:
            continue
        wait = registration.wait
        if not isinstance(wait, MessageWorkWait):
            continue
        if not any(match.reply_to == outbound_message_id for match in wait.matches):
            continue
        if item.context_id in seen:
            continue
        seen.add(item.context_id)
        owners.append(item.context_id)
    return tuple(owners)


def wait_names_outbound(wait: MessageWorkWait, outbound_message_id: MessageId) -> bool:
    """Whether this Message wait is a reply wait on the named outbound."""

    return any(match.reply_to == outbound_message_id for match in wait.matches)


def derive_inbound_reply_refusal_command_id(
    event_idempotency_key: str,
    owner_context_id: ContextId,
) -> CommandId:
    """Stable identity of one refusal fact for one event and one owner Task."""

    return CommandId(
        derive_intent_digest(
            "inbound-reply-refusal",
            event_idempotency_key,
            str(owner_context_id),
        )
    )


def decide_refuse_wait(
    *,
    work_item_id: WorkItemId,
    registration_id: MessageId,
    refusal_message_id: MessageId,
    outbound_message_id: MessageId,
    state: WorkState,
    schedules: ScheduleState,
) -> ResolveWaitDecision:
    """Settle a Message wait from the refusal fact, never from a match.

    Does not call ``message_matches``: a refusal is not a posted reply, and
    ``decide_resolve_wait`` always assigns ``matching_message``.
    """

    item = item_for_registration(state, registration_id)
    if item.work_item_id != work_item_id:
        raise WorkTransitionError(
            "decide_refuse_wait: registration owner mismatch; "
            f"registration_id={registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={work_item_id!r}"
        )
    if item.phase is not WorkPhase.ACTIVE:
        raise WorkTransitionError(
            "decide_refuse_wait: WorkItem is not active; "
            f"work_item_id={item.work_item_id!r} phase={item.phase.value!r}"
        )
    wait = item.active_wait
    if wait is None:
        raise WorkTransitionError("decide_refuse_wait: unresolved wait is missing")
    if not isinstance(wait.wait, MessageWorkWait):
        raise WorkTransitionError(
            "decide_refuse_wait: active wait is not a Message wait"
        )
    if not wait_names_outbound(wait.wait, outbound_message_id):
        raise WorkTransitionError(
            "decide_refuse_wait: refusal does not name a reply_to of this wait; "
            f"outbound_message_id={outbound_message_id!r}"
        )
    schedule = pending_work_deadline(item, schedules)
    schedule_cancelled = None
    if schedule is not None:
        schedule_cancelled = decide_cancel_schedule(
            CancelSchedule(
                schedule_id=schedule.schedule_id,
                reason=ScheduleCancelReason.REQUESTED,
            ),
            schedules,
        )
    return ResolveWaitDecision(
        work_wait_resolved=WorkWaitResolved(
            work_item_id=item.work_item_id,
            registration_id=registration_id,
            resolution_ids=(refusal_message_id,),
            wake_reason=WorkWaitWakeReason.REFUSED,
        ),
        schedule_cancelled=schedule_cancelled,
    )


class WorkWaitReplyRefusedPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=WorkWaitReplyRefused,
            location="job.work.reply_refused.projection",
        )
        projection = WorkWaitReplyRefusedProjection(
            outbound_message_id=str(payload.outbound_message_id),
            reason=payload.reason,
            cause=payload.cause,
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


def work_wait_reply_refused_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """The wait is already settled; the item states the cause."""

    del context
    if not isinstance(message.data, WorkWaitReplyRefused):
        return ()
    return (
        "The awaited reply was refused. Read cause on this item. "
        "The wait is settled; a later real reply does not re-resolve it.",
    )


WORK_WAIT_REPLY_REFUSED_VISIBILITY = MessageVisibility(
    audience=OwnerContextAudience(field="owner_context_id"),
    wake=WakeAlways(),
)


def install_wait_reply_refused_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    """Register the waiter-facing refusal fact's presentation and guide."""

    registry.register_presentation(
        WORK_WAIT_REPLY_REFUSED,
        MessagePresentation(projector=WorkWaitReplyRefusedPresentation()),
        owner="core.work",
        visibility=WORK_WAIT_REPLY_REFUSED_VISIBILITY,
    )
    guide_registry.register(
        MessageGuideContribution(
            target=WORK_WAIT_REPLY_REFUSED,
            contributor_id="wait-reply-refused",
            contributor=work_wait_reply_refused_guide,
            injection_rule=(
                "Runs when a work.wait.reply_refused Message is projected "
                "to the Task that owns the wait. The item names the refused "
                "outbound message and the producer-stated cause."
            ),
        ),
        owner="core.work",
    )


__all__ = [
    "MAX_REPLY_REFUSAL_CAUSE_CHARS",
    "WORK_WAIT_REPLY_REFUSED",
    "WORK_WAIT_REPLY_REFUSED_VISIBILITY",
    "InboundReplyRefusalReason",
    "RecordInboundReplyRefusal",
    "WorkWaitReplyRefused",
    "WorkWaitReplyRefusedPresentation",
    "WorkWaitReplyRefusedProjection",
    "bounded_reply_refusal_cause",
    "decide_refuse_wait",
    "derive_inbound_reply_refusal_command_id",
    "inbound_reply_refusal_cause",
    "inbound_reply_refusal_reason",
    "ingest_failure_cause",
    "install_wait_reply_refused_presentation",
    "wait_names_outbound",
    "waiting_owner_context_ids",
    "work_wait_reply_refused_guide",
]
