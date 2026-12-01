"""Public immutable Context event command results."""

from perdura.abi.plugin.events import EventSubscriptionStatus, SubscriptionId
from perdura.primitive.identities import ContextId
from pydantic import BaseModel


class EventCancellation(BaseModel, frozen=True):
    status: EventSubscriptionStatus
    context_id: ContextId
    event_id: SubscriptionId


class EventResumption(BaseModel, frozen=True):
    status: EventSubscriptionStatus
    context_id: ContextId
    event_id: SubscriptionId


__all__ = ("EventCancellation", "EventResumption")
