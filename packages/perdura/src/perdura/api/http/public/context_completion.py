"""Public read of whether a Context's own work has stopped."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.public.context_completion import ContextCompletionView
from perdura.primitive.identities import ContextId, MessageId

router = APIRouter(
    prefix="/api/v1", tags=["contexts"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.get(
    "/contexts/{context_id}/completion",
    response_model=ContextCompletionView,
    operation_id="contexts.completion",
)
async def get_context_completion(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    message_id: str | None = None,
    wait: bool = False,
    until_question: bool = False,
) -> ContextCompletionView:
    return await invoke_application(
        request,
        services.context_completion.observe(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC),
            ContextId(context_id),
            message_id=None if message_id is None else MessageId(message_id),
            wait=wait,
            until_question=until_question,
        ),
    )
