"""The Public Context report is one typed observation without execution addressing."""

from fastapi.routing import APIRoute
from perdura.api.http.router_catalog import PLANE_ROUTERS, HttpPlane


def test_a_context_has_a_public_completion_observation() -> None:
    operations = {
        route.operation_id: (route.path, route.methods)
        for router in PLANE_ROUTERS[HttpPlane.PUBLIC]
        for route in router.routes
        if isinstance(route, APIRoute)
    }
    assert operations["contexts.completion"] == (
        "/api/v1/contexts/{context_id}/completion",
        {"GET"},
    )
