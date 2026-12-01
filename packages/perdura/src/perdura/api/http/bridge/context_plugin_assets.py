"""Bridge transport for Context-owned Plugin dashboard assets."""

from fastapi import APIRouter, Request, Response
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import PluginPortUseCasesDep, get_server_state
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    BINARY_RESPONSE_DOCUMENTATION,
)
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.infra.resource.plugin_ui_assets import plugin_ui_asset
from perdura.primitive.identities import CapabilityToken, ContextId

router = APIRouter(responses=APPLICATION_PROBLEM_RESPONSES)


@router.get(
    "/bridge/v1/contexts/{bridge_token}/{context_id}/plugins/{name}/{file_path:path}",
    response_class=Response,
    responses=BINARY_RESPONSE_DOCUMENTATION,
)
async def dashboard_context_plugin_asset(
    request: Request,
    bridge_token: str,
    context_id: str,
    name: str,
    file_path: str,
    ports: PluginPortUseCasesDep,
) -> Response:
    capability = CapabilityToken(bridge_token)
    authorization = await invoke_application(
        request,
        ports.authenticate_context_asset(
            bridge_token=capability,
            context_id=ContextId(context_id),
            plugin_name=name,
        ),
    )
    request.state.principal_id = authorization.principal_id
    request.state.capabilities = authorization.capabilities
    context = request_call_context(
        request,
        source_plane=BoundarySourcePlane.BRIDGE,
    )
    asset = await invoke_application(
        request,
        ports.read_context_asset(
            context,
            context_id=ContextId(context_id),
            plugin_name=name,
            bridge_token=capability,
            file_path=file_path,
        ),
    )
    if asset.own_page and request.headers.get("sec-fetch-dest") != "iframe":
        return Response(status_code=404)
    content, headers = plugin_ui_asset(
        asset.content,
        asset.media_type,
        dashboard_assets_dir=get_server_state(request).dashboard_assets_dir,
        command_app=asset.command_app,
        own_page=asset.own_page,
    )
    return Response(content=content, media_type=asset.media_type, headers=headers)


__all__ = ["router"]
