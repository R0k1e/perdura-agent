"""Native Public interactions capability."""

from __future__ import annotations

from perdura.sdk._generated.client_types import (
    ClientCallOptions,
    IdempotencyKey,
)
from perdura.sdk._generated.models import (
    AuthorizationBlockReview,
    AuthorizationReviewReceipt,
    ContextId,
    InteractionReply,
    InteractionResult,
)
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk._options import keyed_options
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class InteractionAPI:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def respond(
        self,
        context_id: ContextId,
        reply: InteractionReply,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[InteractionResult, RemoteFailure]:
        return await self._backend.respond_to_interaction(
            context_id,
            reply,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def review_block(
        self,
        context_id: ContextId,
        review: AuthorizationBlockReview,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[AuthorizationReviewReceipt, RemoteFailure]:
        return await self._backend.review_authorization_block(
            context_id,
            review,
            call_options=keyed_options(self._options, idempotency_key),
        )
