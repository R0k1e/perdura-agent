"""Record the model request an inference was interrupted in.

The commands that end an inference early emit this fact beside the terminal
one, so both commit in one transaction.
"""

from collections.abc import Callable

from perdura.abi.plugin.provider import ProviderAttempt
from perdura.kernel.context.code_run_definitions import (
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.execution.provider_calls import InterruptedCall
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field


class OpenModelRequest(BaseModel):
    """A request without a recorded outcome, and the provider calls it made.

    `calls` ended with a provider error; `interrupted` had no outcome yet.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    origin: ContextInferenceOrigin
    turn: int = Field(ge=0)
    requested_at: OccurredAt
    calls: tuple[ProviderAttempt, ...] = ()
    interrupted: InterruptedCall | None = None

    def record(self, context_id: ContextId) -> InferenceRequestRecorded:
        return InferenceRequestRecorded(
            context_id=context_id,
            inference_origin=self.origin,
            inference_turn=self.turn,
            requested_at=self.requested_at,
            failure=self.calls[-1].code if self.interrupted is None else None,
            calls=self.calls,
            interrupted=self.interrupted,
        )


type OpenRequestReader = Callable[[ContextId], OpenModelRequest | None]


def no_open_request(context_id: ContextId) -> None:
    """The reader of a composition that makes no model request."""

    del context_id


__all__ = [
    "OpenModelRequest",
    "OpenRequestReader",
    "no_open_request",
]
