"""Host-owned root transport."""

from fastapi import APIRouter
from fastapi.responses import RedirectResponse
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES

router = APIRouter(responses=APPLICATION_PROBLEM_RESPONSES)


@router.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/dashboard/ui")


__all__ = ["router"]
