"""Single router catalog authority for each external HTTP plane."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.routing import APIRoute
from starlette.routing import Match
from starlette.types import Scope

from .bridge.context_plugin_assets import router as context_plugin_assets_router
from .bridge.plugin_assets import router as plugin_assets_router
from .bridge.plugin_ports import router as plugin_ports_router
from .dashboard.assets import router as dashboard_assets_router
from .dashboard.authentication import router as dashboard_authentication_router
from .dashboard.backend import router as backend_router
from .dashboard.context_activity import router as context_activity_router
from .dashboard.context_channels import events as dashboard_context_channel_events
from .dashboard.context_channels import router as dashboard_context_channels_router
from .dashboard.context_events import router as context_events_dashboard_router
from .dashboard.context_exports import router as context_exports_router
from .dashboard.context_files import router as context_files_dashboard_router
from .dashboard.context_lifecycle import router as dashboard_context_lifecycle_router
from .dashboard.context_memory import router as context_memory_router
from .dashboard.context_plugins import router as context_plugins_router
from .dashboard.context_settings import router as context_settings_router
from .dashboard.context_steps import router as context_steps_router
from .dashboard.context_steps import workspace_steps_router
from .dashboard.contexts import router as contexts_router
from .dashboard.diagnostics import router as runtime_router
from .dashboard.event_transport import router as event_transport_router
from .dashboard.event_transport import stream as dashboard_event_transport
from .dashboard.health import router as health_router
from .dashboard.interactions import router as dashboard_interactions_router
from .dashboard.mcp_oauth import router as dashboard_mcp_oauth_router
from .dashboard.message_history import router as message_history_router
from .dashboard.observability import router as observability_router
from .dashboard.plugins import plugin_im_session_events
from .dashboard.plugins import router as plugins_router
from .dashboard.projections import context_events as context_projection_events
from .dashboard.projections import events as projection_events
from .dashboard.projections import router as projections_router
from .dashboard.run_events import events as dashboard_run_events
from .dashboard.run_events import router as dashboard_run_events_router
from .dashboard.search import router as search_router
from .dashboard.settings import router as settings_router
from .dashboard.setup import router as setup_router
from .dashboard.updates import router as updates_router
from .dashboard.workspace_lifecycle import (
    router as dashboard_workspace_lifecycle_router,
)
from .host.health import router as transport_health_router
from .host.mcp_oauth import router as host_mcp_oauth_router
from .host.root import router as root_router
from .ingress.webhooks import router as ingress_router
from .plane import HttpPlane
from .public.authentication import router as authentication_router
from .public.context_channels import events as context_channel_events
from .public.context_channels import router as context_channels_router
from .public.context_events import router as context_events_router
from .public.context_files import router as context_files_router
from .public.context_lifecycle import router as public_context_lifecycle_router
from .public.context_work_items import router as context_work_items_router
from .public.files import router as files_router
from .public.interactions import router as interactions_router
from .public.workspace_lifecycle import router as public_workspace_lifecycle_router

PUBLIC_ROUTERS: tuple[APIRouter, ...] = (
    authentication_router,
    public_workspace_lifecycle_router,
    public_context_lifecycle_router,
    context_work_items_router,
    context_events_router,
    context_channels_router,
    interactions_router,
    files_router,
    context_files_router,
)

DASHBOARD_ROUTERS: tuple[APIRouter, ...] = (
    event_transport_router,
    dashboard_authentication_router,
    context_activity_router,
    message_history_router,
    dashboard_workspace_lifecycle_router,
    dashboard_context_lifecycle_router,
    observability_router,
    projections_router,
    dashboard_run_events_router,
    context_settings_router,
    context_exports_router,
    context_plugins_router,
    context_steps_router,
    workspace_steps_router,
    search_router,
    context_events_dashboard_router,
    dashboard_context_channels_router,
    contexts_router,
    context_files_dashboard_router,
    updates_router,
    dashboard_interactions_router,
    backend_router,
    context_memory_router,
    setup_router,
    health_router,
    runtime_router,
    settings_router,
    plugins_router,
    dashboard_mcp_oauth_router,
)

INGRESS_ROUTERS: tuple[APIRouter, ...] = (ingress_router,)

BRIDGE_ROUTERS: tuple[APIRouter, ...] = (
    plugin_ports_router,
    plugin_assets_router,
    context_plugin_assets_router,
)

HOST_ROUTERS: tuple[APIRouter, ...] = (
    dashboard_assets_router,
    root_router,
    transport_health_router,
    host_mcp_oauth_router,
)

PLANE_ROUTERS: dict[HttpPlane, tuple[APIRouter, ...]] = {
    HttpPlane.PUBLIC: PUBLIC_ROUTERS,
    HttpPlane.DASHBOARD: DASHBOARD_ROUTERS,
    HttpPlane.INGRESS: INGRESS_ROUTERS,
    HttpPlane.BRIDGE: BRIDGE_ROUTERS,
    HttpPlane.HOST: HOST_ROUTERS,
}


def _plane_routes(routers: tuple[APIRouter, ...]) -> tuple[APIRoute, ...]:
    routes: list[APIRoute] = []
    for router in routers:
        for route in router.routes:
            if not isinstance(route, APIRoute):
                raise TypeError(
                    "A plane router must declare its routes directly; "
                    f"{router!r} holds a {type(route).__name__}."
                )
            routes.append(route)
    return tuple(routes)


# Every route of each plane, in the order create_app includes them. Admission
# resolves a request against this table rather than against the ASGI app a
# middleware wraps: that app is whatever the next middleware happens to be, and
# FastAPI's own route table holds each included router as one opaque branch.
PLANE_ROUTES: dict[HttpPlane, tuple[APIRoute, ...]] = {
    plane: _plane_routes(routers) for plane, routers in PLANE_ROUTERS.items()
}

# Streaming membership is declared by endpoint identity in the router catalog.
# Admission resolves the request against PLANE_ROUTES, so this is not a second
# path table and does not inspect a response that does not exist yet.
STREAMING_ROUTE_ENDPOINTS = frozenset(
    {
        dashboard_event_transport,
        plugin_im_session_events,
        dashboard_run_events,
        projection_events,
        context_projection_events,
        context_channel_events,
        dashboard_context_channel_events,
    }
)


def is_streaming_route(route: APIRoute) -> bool:
    return route.endpoint in STREAMING_ROUTE_ENDPOINTS


def is_streaming_request(plane: HttpPlane, scope: Scope) -> bool:
    """Whether the plane route this request resolves to is a stream.

    The first route that fully matches decides, as it does in the router.
    """
    for route in PLANE_ROUTES[plane]:
        match, _child_scope = route.matches(scope)
        if match is Match.FULL:
            return is_streaming_route(route)
    return False


def streaming_routes_for_plane(plane: HttpPlane) -> tuple[APIRoute, ...]:
    return tuple(route for route in PLANE_ROUTES[plane] if is_streaming_route(route))


__all__ = (
    "BRIDGE_ROUTERS",
    "DASHBOARD_ROUTERS",
    "HOST_ROUTERS",
    "INGRESS_ROUTERS",
    "PLANE_ROUTERS",
    "PLANE_ROUTES",
    "PUBLIC_ROUTERS",
    "STREAMING_ROUTE_ENDPOINTS",
    "HttpPlane",
    "is_streaming_request",
    "is_streaming_route",
    "streaming_routes_for_plane",
)
