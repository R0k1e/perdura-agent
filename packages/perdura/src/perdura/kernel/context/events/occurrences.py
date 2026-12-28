"""What occurred for a subscription: one row for each firing or refused arrival.

The row holds what occurred, and the facts and inputs about it only name it. It
stays for as long as the Context does.
"""

from __future__ import annotations

from perdura.abi.execution.done_when import ConditionRejection
from perdura.abi.plugin.events import (
    EventSourceValue,
    EventSubscriptionOrigin,
    FileEventValue,
    MessageEventValue,
    SubscriptionId,
    TimerEventValue,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    code_run_id_of,
    event_code_command_id,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.models import EventActionId, EventSubscriptionRecord
from perdura.kernel.messaging.rows import row_key
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict, Field


class SourceRefusal(BaseModel):
    """Why the condition of a source did not let an arrival fire."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: ConditionRejection
    detail: str = Field(min_length=1, max_length=512)


class EventOccurrence(BaseModel):
    """One occurrence, and what became of it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The fact that recorded it.
    message_id: MessageId
    subscription_id: SubscriptionId
    occurred_at: OccurredAt
    source: EventSourceValue
    # The function it runs; without one it wakes the model.
    action: EventActionId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Set only on a firing of a released `spawn` action: whether its command was
    # to run, or was skipped because an earlier firing's still waited. The
    # Operation that ran it is claimed by the fact of the firing.
    command_selected: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Its function has not been submitted yet, and still will be.
    waits: bool = Field(default=False, exclude_if=lambda value: not value)
    # Set for an arrival that did not fire.
    refused: SourceRefusal | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def serial(self) -> bool:
        """A timer tick waits for the preceding action of its subscription."""

        return isinstance(self.source, TimerEventValue)

    @property
    def code_run_id(self) -> CodeRunId:
        """The CodeRun of its function, whether or not it was submitted."""

        return code_run_id_of(event_code_command_id(self.message_id))

    @property
    def claimed_message_id(self) -> MessageId | None:
        return self.source.id if isinstance(self.source, MessageEventValue) else None

    @property
    def file(self) -> str | None:
        """The lookup value of the file it is about."""

        if not isinstance(self.source, FileEventValue):
            return None
        return file_lookup(self.subscription_id, self.source.path)

    def runs_for(
        self, record: EventSubscriptionRecord | None, *, owner: ContextId
    ) -> bool:
        """Whether its function is still the one of its subscription.

        An exhausted subscription still runs its last occurrence.
        """

        return (
            self.action is not None
            and record is not None
            and not record.cancelled
            and record.subscription.subscription_id == self.subscription_id
            and record.subscription.origin is EventSubscriptionOrigin.AGENT
            and record.subscription.owner_context_id == owner
            and record.subscription.action == self.action
        )


def file_lookup(subscription_id: SubscriptionId, path: str) -> str:
    return row_key(str(subscription_id), path)


class EventFiringDispatchRefused(ContextCommandRefused):
    """The occurrence lost admission to its callback before submission."""


__all__ = [
    "EventFiringDispatchRefused",
    "EventOccurrence",
    "SourceRefusal",
    "file_lookup",
]
