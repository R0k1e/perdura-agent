"""Context ownership adapter for the existing communication and delivery reducers."""

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.kernel.communication.messages import DELIVERY_REQUESTED, DeliveryRequested
from perdura.kernel.communication.reducer import reduce_communication
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.definitions import reduce_delivery_message
from perdura.kernel.delivery.models import DeliveryState
from perdura.kernel.delivery.reducer import reduce_delivery_requested
from pydantic import BaseModel


def reduce_context_communication(state: BaseModel, message: Message) -> BaseModel:
    current = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.communication.state"
    )
    communication = reduce_communication(current.communication, message)
    delivery = current.delivery
    if message.meta.name == DELIVERY_REQUESTED:
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=DeliveryRequested,
            location="context.communication.delivery",
        )
        delivery = reduce_delivery_requested(delivery, payload)
    return current.model_copy(
        update={"communication": communication, "delivery": delivery}
    )


def select_context_delivery(state: BaseModel) -> tuple[DeliveryState, ScheduleState]:
    current = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.delivery.selector"
    )
    return current.delivery, current.schedules


def reduce_context_delivery(state: BaseModel, message: Message) -> BaseModel:
    current = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.delivery.state"
    )
    return current.model_copy(
        update={"delivery": reduce_delivery_message(current.delivery, message)}
    )
