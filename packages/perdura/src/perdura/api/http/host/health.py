"""Host process liveness transport."""

from fastapi import APIRouter
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES

router = APIRouter(tags=["health"], responses=APPLICATION_PROBLEM_RESPONSES)


@router.get("/health")
async def transport_health() -> dict[str, str]:
    return {"status": "ok"}


__all__ = ["router"]
