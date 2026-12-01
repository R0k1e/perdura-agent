"""Native Public interactions capability."""

from __future__ import annotations

from typing import Protocol

from perdura.sdk._generated.client_types import (
    IdempotencyKey,
)
from perdura.sdk._generated.models import (
    AuthorizationBlockReview,
    AuthorizationReviewReceipt,
    ContextId,
    InteractionReply,
    InteractionResult,
)
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class InteractionAPI(Protocol):
    async def respond(
        self,
        context_id: ContextId,
        reply: InteractionReply,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[InteractionResult, RemoteFailure]: ...

    async def review_block(
        self,
        context_id: ContextId,
        review: AuthorizationBlockReview,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[AuthorizationReviewReceipt, RemoteFailure]: ...
