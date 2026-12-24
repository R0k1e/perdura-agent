"""Record the model request an inference was interrupted in.

The commands that end an inference early emit this fact beside the terminal
one, so both commit in one transaction.
"""

from collections.abc import Callable

from perdura.abi.notice.message import Message, MessageMeta, MessageSource
from perdura.abi.plugin.provider import ProviderAttempt
from perdura.kernel.context.code_run_definitions import (
    INFERENCE_REQUEST_RECORDED,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.provider_calls import InterruptedCall
from perdura.kernel.messaging.command import CommandResolver
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.message_log import MessageLog
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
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


def open_request_resolver[InputT: BaseModel](
    model: type[InputT],
    context_of: Callable[[InputT], ContextId],
    read: OpenRequestReader,
) -> CommandResolver:
    """Hand a command the request its Context has open when it is decided."""

    async def resolve(
        data: BaseModel, message_log: MessageLog
    ) -> OpenModelRequest | None:
        del message_log
        if not isinstance(data, model):
            raise TypeError("An interruption resolves its own command input")
        return read(context_of(data))

    return resolve


def interrupted_request(
    state: ContextState,
    inference_id: OperationId,
    resolved: BaseModel | None,
    *,
    at: OccurredAt,
    source: MessageSource,
) -> tuple[Message, ...]:
    """The fact of the request `inference_id` had open, unless it is recorded."""

    if (
        not isinstance(resolved, OpenModelRequest)
        or resolved.origin.operation_id != inference_id
        or any(
            turn.turn == resolved.turn
            for turn in state.code_runs.turns_for_inference(inference_id)
        )
    ):
        return ()
    context_id = state.record.context_id
    return (
        Message(
            meta=MessageMeta(
                id=MessageId(
                    derive_intent_digest(
                        "inference.request.interrupted",
                        str(context_id),
                        str(inference_id),
                        str(resolved.turn),
                    )
                ),
                name=INFERENCE_REQUEST_RECORDED,
                source=source,
                at=at,
            ),
            data=resolved.record(context_id),
        ),
    )


__all__ = [
    "OpenModelRequest",
    "OpenRequestReader",
    "interrupted_request",
    "no_open_request",
    "open_request_resolver",
]
