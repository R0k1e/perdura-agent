"""Bridge transport for capability-authorized Plugin frontend assets."""

from fastapi import APIRouter, Request, Response
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    BINARY_RESPONSE_DOCUMENTATION,
)
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.primitive.identities import CapabilityToken

router = APIRouter(
    prefix="/bridge/v1/plugin-assets",
    tags=["plugin-assets"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.get(
    "/{asset_token}/{plugin_name}/{file_path:path}",
    response_class=Response,
    responses=BINARY_RESPONSE_DOCUMENTATION,
)
async def plugin_ui_asset_route(
    request: Request,
    asset_token: str,
    plugin_name: str,
    file_path: str,
    services: ApplicationServicesDep,
) -> Response:
    capability = CapabilityToken(asset_token)
    authorization = await invoke_application(
        request,
        services.plugins.authenticate_bridge_asset(
            plugin_name=plugin_name,
            asset_token=capability,
        ),
    )
    request.state.principal_id = authorization.principal_id
    request.state.capabilities = authorization.capabilities
    context = request_call_context(request, source_plane=BoundarySourcePlane.BRIDGE)
    asset = await invoke_application(
        request,
        services.plugins.bridge_asset(
            context,
            plugin_name,
            capability,
            file_path,
        ),
    )
    return Response(content=asset.content, media_type=asset.media_type)


__all__ = ["router"]
