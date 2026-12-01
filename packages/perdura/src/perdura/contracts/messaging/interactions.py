"""Committed application receipt before interaction plane projection."""

from perdura.primitive.identities import ContextId, MessageId, RunId
from pydantic import BaseModel, ConfigDict


class InteractionResponseReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    context_id: ContextId
    # None for a card a subscription raised.
    run_id: RunId | None
    message_id: MessageId
    name: str | None = None
    decision: str | None = None
    selected_value: str | None = None
    count: int | None = None
