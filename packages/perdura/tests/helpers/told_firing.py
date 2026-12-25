"""A firing as the model reads it in an input."""

from perdura.abi.plugin.events import EventSourceValue, SubscriptionId
from perdura.primitive.identities import MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict


class ToldFiring(BaseModel):
    """The body of an `event.fired` input; its names are what Agents rely on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    source: EventSourceValue
    # A firing that runs a function is not told to the model.
    action: None
    timer_due_at: OccurredAt | None
    last_firing: bool = False
    claimed_input: MessageId | None = None


__all__ = ["ToldFiring"]
