"""Fixed Host callback for operator-authorized remote MCP servers."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane, boundary_result
from perdura.app.mcp_oauth_protocol import MCP_OAUTH_CALLBACK_PATH
from perdura.app.mcp_oauth_use_cases import McpOAuthCallbackView

from ..deps import ApplicationServicesDep, get_server_state

router = APIRouter(tags=["mcp-oauth"], responses=APPLICATION_PROBLEM_RESPONSES)


@router.get(MCP_OAUTH_CALLBACK_PATH, response_model=McpOAuthCallbackView)
async def mcp_oauth_callback(
    request: Request,
    services: ApplicationServicesDep,
    state: str = Query(min_length=1),
    iss: str | None = Query(default=None),
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
) -> McpOAuthCallbackView:
    request_call_context(request, source_plane=BoundarySourcePlane.HOST)
    service = services.mcp_oauth
    return await invoke_application(
        request,
        boundary_result(
            lambda: service.callback(
                services.runtime,
                state=state,
                issuer=iss,
                code=code,
                error=error,
                error_description=error_description,
                host_url=get_server_state(request).transport_authority.local_url,
            )
        ),
    )


__all__ = ["router"]
