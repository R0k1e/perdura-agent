"""Context ownership adapter for the communication reducer."""

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.kernel.communication.reducer import reduce_communication
from perdura.kernel.context.state import ContextState
from pydantic import BaseModel


def reduce_context_communication(state: BaseModel, message: Message) -> BaseModel:
    current = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.communication.state"
    )
    return current.model_copy(
        update={"communication": reduce_communication(current.communication, message)}
    )
