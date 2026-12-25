"""Dashboard-only operator routes for remote MCP authorization."""

from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.api.http.boundary import (
    invoke_application,
    request_call_context,
)
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane, boundary_result
from perdura.app.mcp_oauth_protocol import ClientRegistration
from perdura.app.mcp_oauth_use_cases import (
    McpOAuthAuthorizationStartView,
    McpOAuthCallbackView,
)
from perdura.contracts.dashboard.mcp_oauth import (
    McpOAuthBeginRequest,
    McpOAuthStepUpRequest,
)

from ..deps import (
    ApplicationServicesDep,
    DashboardMutationContextDep,
    get_server_state,
)

router = APIRouter(
    prefix="/ui-api/v1/mcp/oauth",
    tags=["mcp-oauth"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.post("/{connect_id:path}/begin", response_model=McpOAuthAuthorizationStartView)
async def begin_mcp_oauth(
    connect_id: str,
    request: Request,
    body: McpOAuthBeginRequest,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> McpOAuthAuthorizationStartView:
    request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    service = services.mcp_oauth
    return await invoke_application(
        request,
        boundary_result(
            lambda: service.begin(
                services.runtime,
                connect_id,
                scopes=body.scopes,
                client=ClientRegistration(
                    client_id=body.client_id,
                    client_id_metadata_document=body.client_id_metadata_document,
                ),
                host_url=get_server_state(request).transport_authority.local_url,
                operation_key=context.idempotency_key,
            )
        ),
    )


@router.get("/{connect_id:path}", response_model=McpOAuthCallbackView)
async def mcp_oauth_status(
    connect_id: str,
    request: Request,
    services: ApplicationServicesDep,
) -> McpOAuthCallbackView:
    request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    service = services.mcp_oauth
    return await invoke_application(
        request,
        boundary_result(lambda: service.status(services.runtime, connect_id)),
    )


@router.post("/{connect_id:path}/refresh", response_model=McpOAuthCallbackView)
async def refresh_mcp_oauth(
    connect_id: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> McpOAuthCallbackView:
    del context
    request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    service = services.mcp_oauth
    return await invoke_application(
        request,
        boundary_result(lambda: service.refresh(services.runtime, connect_id)),
    )


@router.post(
    "/{connect_id:path}/step-up", response_model=McpOAuthAuthorizationStartView
)
async def step_up_mcp_oauth(
    connect_id: str,
    request: Request,
    body: McpOAuthStepUpRequest,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> McpOAuthAuthorizationStartView:
    request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    service = services.mcp_oauth
    return await invoke_application(
        request,
        boundary_result(
            lambda: service.begin_step_up(
                services.runtime,
                connect_id,
                body.scopes,
                host_url=get_server_state(request).transport_authority.local_url,
                operation_key=context.idempotency_key,
            )
        ),
    )


__all__ = ["router"]
