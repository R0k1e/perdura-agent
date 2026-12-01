"""Generic frontend-to-plugin-port HTTP bridge."""

from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.abi.json import JsonObject, JsonValue
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.primitive.identities import CapabilityToken

from ..deps import (
    PluginPortUseCasesDep,
)

router = APIRouter(prefix="/bridge/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.post(
    "/plugin-ports/{bridge_token}/{port_name:path}",
    operation_id="bridge_ports.call",
)
async def post_plugin_port_call(
    bridge_token: str,
    port_name: str,
    payload: JsonObject,
    request: Request,
    ports: PluginPortUseCasesDep,
) -> JsonValue:
    capability = CapabilityToken(bridge_token)
    authorization = await invoke_application(
        request,
        ports.authenticate_bridge(capability),
    )
    request.state.principal_id = authorization.principal_id
    request.state.capabilities = authorization.capabilities
    context = request_call_context(
        request,
        source_plane=BoundarySourcePlane.BRIDGE,
    )
    return await invoke_application(
        request,
        ports.dispatch_bridge_call(
            context,
            bridge_token=capability,
            port_name=port_name,
            request=payload,
        ),
    )


__all__ = ["router"]
