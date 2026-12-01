"""Lookup coordinates for one canonical native provider attempt, never a grant."""

from perdura.kernel.communication.messages import ProviderTarget
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.primitive.identities import ContextId, DeliveryId, EndpointId, MessageId
from pydantic import BaseModel, ConfigDict


class NativeDeliveryReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    delivery_id: DeliveryId
    message_id: MessageId
    attempt: AttemptOrdinal
    endpoint_id: EndpointId
    provider_target: ProviderTarget
