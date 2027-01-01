"""Dashboard native interactions with separately declared input and output contracts."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.contracts.dashboard.interactions import (
    DashboardInteractionReply,
    DashboardInteractionResult,
    DashboardSecretInteractionReply,
)
from perdura.contracts.public.interaction.responses import (
    AuthorizationBlockReview,
    AuthorizationReviewReceipt,
    InteractionReply,
    SecretInteractionReply,
)
from perdura.primitive.identities import ContextId, InferenceAddress

router = APIRouter(
    prefix="/ui-api/v1", tags=["interactions"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.post(
    "/contexts/{context_id}/channels/messages/respond",
    response_model=DashboardInteractionResult,
    operation_id="dashboard_interactions.respond",
)
async def respond(
    request: Request,
    context_id: str,
    reply: DashboardInteractionReply,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardInteractionResult:
    view = await invoke_application(
        request,
        services.interactions.respond(
            ContextId(context_id),
            InteractionReply.model_validate(reply.model_dump()),
            call_context=call,
        ),
    )
    return DashboardInteractionResult.model_validate(
        {
            **view.model_dump(exclude={"run_id"}),
            "inference_id": None
            if view.run_id is None
            else InferenceAddress(str(view.run_id)),
        }
    )


@router.post(
    "/contexts/{context_id}/channels/messages/review-block",
    response_model=AuthorizationReviewReceipt,
    operation_id="dashboard_interactions.review_block",
)
async def review_block(
    request: Request,
    context_id: str,
    review: AuthorizationBlockReview,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> AuthorizationReviewReceipt:
    return await invoke_application(
        request,
        services.interactions.revise_recorded_block(
            ContextId(context_id), review, call_context=call
        ),
    )


@router.post(
    "/contexts/{context_id}/channels/messages/respond-secret",
    response_model=DashboardInteractionResult,
    operation_id="dashboard_interactions.respond_secret",
)
async def respond_secret(
    request: Request,
    context_id: str,
    reply: DashboardSecretInteractionReply,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardInteractionResult:
    view = await invoke_application(
        request,
        services.secret_interactions.respond(
            ContextId(context_id),
            SecretInteractionReply.model_validate(reply.model_dump()),
            call_context=call,
        ),
    )
    return DashboardInteractionResult.model_validate(
        {
            **view.model_dump(exclude={"run_id"}),
            "inference_id": None
            if view.run_id is None
            else InferenceAddress(str(view.run_id)),
        }
    )
