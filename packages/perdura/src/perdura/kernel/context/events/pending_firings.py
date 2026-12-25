"""The event occurrences that still own an unsubmitted callback."""

from __future__ import annotations

from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSourceValue,
    EventSubscriptionOrigin,
    MessageEventValue,
    SubscriptionId,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    code_run_id_forms,
    event_code_command_id,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.models import EventFired, EventSubscriptionRecord
from perdura.primitive.identities import ContextId, LogPosition, MessageId
from pydantic import BaseModel, ConfigDict, Field


class PendingEventFiring(BaseModel):
    """One committed action occurrence, kept only until dispatch or invalidation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    position: LogPosition = Field(gt=0)
    subscription_id: SubscriptionId
    action: EventFunctionAction
    source: EventSourceValue
    # The instructions revision the firing committed under; it gates nothing.
    goal_revision: int = Field(ge=0)

    @property
    def code_run_ids(self) -> tuple[CodeRunId, CodeRunId]:
        return code_run_id_forms(event_code_command_id(self.message_id))

    @property
    def claimed_message_id(self) -> MessageId | None:
        return self.source.id if isinstance(self.source, MessageEventValue) else None

    def matches(
        self, record: EventSubscriptionRecord | None, *, owner: ContextId
    ) -> bool:
        """An exhausted subscription can still own its final committed occurrence."""
        return (
            record is not None
            and not record.cancelled
            and record.subscription.subscription_id == self.subscription_id
            and record.subscription.origin is EventSubscriptionOrigin.AGENT
            and record.subscription.owner_context_id == owner
            and record.subscription.action == self.action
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
        if not pending.matches(record, owner=owner):
            return None
        return pending


class EventFiringDispatchRefused(ContextCommandRefused):
    """The occurrence lost admission to its callback before submission."""
