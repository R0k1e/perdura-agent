"""The event occurrences that still own an unsubmitted callback."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.notice.message import Message
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSourceValue,
    EventSubscriptionOrigin,
    MessageEventValue,
    SubscriptionId,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunSubmission,
    code_run_id_forms,
    event_code_command_id,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.models import EventFired, EventSubscriptionRecord
from perdura.primitive.identities import ContextId, LogPosition, MessageId
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


class PendingEventFiring(BaseModel):
    """One committed action occurrence, kept only until dispatch or invalidation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    position: LogPosition = Field(gt=0)
    subscription_id: SubscriptionId
    action: EventFunctionAction
    source: EventSourceValue
    goal_revision: int = Field(ge=0)

    @property
    def code_run_ids(self) -> tuple[CodeRunId, CodeRunId]:
        return code_run_id_forms(event_code_command_id(self.message_id))

    @property
    def claimed_message_id(self) -> MessageId | None:
        return self.source.id if isinstance(self.source, MessageEventValue) else None

    def matches(
        self,
        record: EventSubscriptionRecord | None,
        *,
        owner: ContextId,
        goal_revision: int,
    ) -> bool:
        """An exhausted subscription can still own its final committed occurrence."""
        return (
            record is not None
            and not record.cancelled
            and record.subscription.subscription_id == self.subscription_id
            and record.subscription.origin is EventSubscriptionOrigin.AGENT
            and record.subscription.owner_context_id == owner
            and record.subscription.action == self.action
            and record.code_goal_revision in {None, goal_revision}
            and self.goal_revision == goal_revision
        )

    @classmethod
    def from_fire(
        cls,
        fire: EventFired,
        *,
        message_id: MessageId,
        position: LogPosition,
        record: EventSubscriptionRecord | None,
        owner: ContextId,
        goal_revision: int,
    ) -> PendingEventFiring | None:
        if fire.action is None:
            return None
        pending = cls(
            message_id=message_id,
            position=position,
            subscription_id=fire.subscription_id,
            action=fire.action,
            source=fire.source,
            goal_revision=goal_revision,
        )
        if not pending.matches(record, owner=owner, goal_revision=goal_revision):
            return None
        return pending


def retained_firing(state: ContextState, firing: PendingEventFiring) -> bool:
    return firing.matches(
        state.events.get(firing.subscription_id),
        owner=state.record.context_id,
        goal_revision=state.code_runs.goal_revision.value,
    )


def dispatchable_firings(state: ContextState) -> tuple[PendingEventFiring, ...]:
    if state.record.paused:
        return ()
    return tuple(
        firing
        for firing in state.pending_event_firings
        if state.events.require(firing.subscription_id).hold is None
    )


class EventFiringDispatchRefused(ContextCommandRefused):
    """The occurrence lost admission to its callback before submission."""


def require_pending_firing(state: ContextState, submission: CodeRunSubmission) -> None:
    if submission.subscription_id is None:
        return
    for firing in dispatchable_firings(state):
        if (
            firing.subscription_id == submission.subscription_id
            and submission.code_run_id in firing.code_run_ids
            and submission.goal_revision == firing.goal_revision
            and submission.claimed_message_id == firing.claimed_message_id
        ):
            return
    raise EventFiringDispatchRefused(
        "Event callback requires its eligible pending firing"
    )


def project_pending_event_firings(
    state: ContextState, *, position: LogPosition, message: Message
) -> ContextState:
    """Project fires and remove them in the same commit as consumption or refusal."""
    pending = state.pending_event_firings
    fact = message.data
    if isinstance(fact, EventFired):
        firing = PendingEventFiring.from_fire(
            fact,
            message_id=message.meta.id,
            position=position,
            record=state.events.get(fact.subscription_id),
            owner=state.record.context_id,
            goal_revision=state.code_runs.goal_revision.value,
        )
        if firing is not None:
            return state.model_copy(
                update={"pending_event_firings": (*pending, firing)}
            )
    if not pending:
        return state
    # Holds keep accepted occurrences. Losing their subscription's action,
    # ownership or goal permanently discards them.
    remaining = tuple(
        firing
        for firing in pending
        if retained_firing(state, firing)
        and not (
            isinstance(fact, CodeRunSubmission)
            and fact.subscription_id == firing.subscription_id
            and fact.code_run_id in firing.code_run_ids
        )
    )
    if len(remaining) == len(pending):
        return state
    return state.model_copy(update={"pending_event_firings": remaining})
