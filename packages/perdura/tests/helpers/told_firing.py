"""A firing as the model reads it in an input."""

from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import SubscriptionId
from pydantic import AwareDatetime, BaseModel, ConfigDict


class ToldFiring(BaseModel):
    """The body of an `event.fired` input; its names are what Agents rely on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    # The name of its Handle, when the Agent holds one.
    subscription: str | None = None
    event: JsonObject
    subscription_ended: bool = False


class ToldMissedFirings(BaseModel):
    """The body of an `event.timer_missed` input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    subscription: str | None = None
    missed_firings: int
    first_missed_at: AwareDatetime
    last_missed_at: AwareDatetime
    next_fire_at: AwareDatetime | None = None
    subscription_ended: bool = False


__all__ = ["ToldFiring", "ToldMissedFirings"]
