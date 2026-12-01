"""Authenticated rotation of the resident Instance operator credential."""

from anyio.to_thread import run_sync
from fastapi import APIRouter, Depends, Request, Response
from perdura.api.http.boundary import boundary_problem_response
from perdura.api.http.deps import (
    NO_CACHE,
    get_public_mutation_context,
    get_server_state,
)
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundaryProblem, UnavailableBoundaryError

router = APIRouter(
    prefix="/api/v1/auth",
    tags=["authentication"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.post(
    "/token:rotate",
    status_code=204,
    operation_id="authentication.rotate",
    dependencies=[Depends(get_public_mutation_context)],
)
async def rotate_token(request: Request) -> Response:
    authority = get_server_state(request).api_token
    if authority is None:
        raise RuntimeError("The authenticated Host must own its API credential.")
    try:
        await run_sync(authority.rotate)
    except (OSError, ValueError):
        return boundary_problem_response(
            request,
            UnavailableBoundaryError(
                problem=BoundaryProblem(
                    message="The Instance API credential could not be rotated."
                )
            ),
        )
    get_server_state(request).services.channels.invalidate_backend()
    return Response(status_code=204, headers=NO_CACHE)
