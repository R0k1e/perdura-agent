"""Public native interaction response transport."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.contracts.public.interaction.responses import (
    AuthorizationBlockReview,
    AuthorizationReviewReceipt,
    InteractionReply,
    InteractionResult,
)
from perdura.primitive.identities import ContextId

router = APIRouter(
    prefix="/api/v1", tags=["interactions"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.post(
    "/contexts/{context_id}/channels/messages/respond",
    response_model=InteractionResult,
    operation_id="interactions.respond",
)
async def respond(
    request: Request,
    context_id: str,
    reply: InteractionReply,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> InteractionResult:
    receipt = await invoke_application(
        request,
        services.interactions.respond(ContextId(context_id), reply, call_context=call),
    )
    return InteractionResult(
        status=receipt.status,
        context_id=receipt.context_id,
        message_id=receipt.message_id,
        name=receipt.name,
        decision=receipt.decision,
        selected_value=receipt.selected_value,
        count=receipt.count,
    )


@router.post(
    "/contexts/{context_id}/channels/messages/review-block",
    response_model=AuthorizationReviewReceipt,
    operation_id="interactions.review_block",
)
async def review_block(
    request: Request,
    context_id: str,
    review: AuthorizationBlockReview,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> AuthorizationReviewReceipt:
    return await invoke_application(
        request,
        services.interactions.revise_recorded_block(
            ContextId(context_id), review, call_context=call
        ),
    )
