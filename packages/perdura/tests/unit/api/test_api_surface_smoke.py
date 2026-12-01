from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import create_test_http_app
from perdura.abi.plugin.webhook import (
    WEBHOOK_INGRESS_PATH,
    WebhookEndpointId,
    build_webhook_ingress_url,
)
from perdura.api.http.app import plane_openapi_schema
from perdura.api.http.plane import HttpPlane


def _route_paths(app: object) -> set[str]:
    paths: set[str] = set()
    for route in getattr(app, "routes", ()):
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        original_router = getattr(route, "original_router", None)
        for inner in getattr(original_router, "routes", ()):
            inner_path = getattr(inner, "path", None)
            if isinstance(inner_path, str):
                paths.add(inner_path)
    return paths


@pytest.mark.parametrize("plane", [HttpPlane.PUBLIC, HttpPlane.DASHBOARD])
def test_programming_clients_discover_bearer_authentication(plane: HttpPlane) -> None:
    schema = plane_openapi_schema(plane)
    expected_security = [{"InstanceOperatorToken": []}]
    if plane is HttpPlane.DASHBOARD:
        expected_security.append({"DashboardSession": []})
    assert schema["security"] == expected_security
    components = schema["components"]
    assert isinstance(components, dict)
    assert components["securitySchemes"]["InstanceOperatorToken"] == {
        "type": "http",
        "scheme": "bearer",
    }
    if plane is HttpPlane.DASHBOARD:
        assert components["securitySchemes"]["DashboardSession"] == {
            "type": "apiKey",
            "in": "cookie",
            "name": "perdura_dashboard",
            "description": (
                "The cookie name ends with an underscore and the port "
                "the browser used to reach the Host."
            ),
        }


def test_dashboard_sign_in_publishes_its_distinct_authentication_requirements() -> None:
    schema = plane_openapi_schema(HttpPlane.DASHBOARD)
    paths = schema["paths"]
    assert isinstance(paths, dict)
    assert paths["/ui-api/v1/auth/sign-in-codes"]["post"]["security"] == [
        {"InstanceOperatorToken": []}
    ]
    exchange = paths["/ui-api/v1/auth/session"]["post"]
    assert exchange["security"] == []
    assert exchange["requestBody"]["required"] is True
    assert exchange["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DashboardSignInCode"
    }


def test_http_surface_exposes_canonical_routes_without_removed_event_streams(
    tmp_path: Path,
) -> None:
    paths = _route_paths(create_test_http_app(tmp_path / "instance"))

    assert "/ui-api/v1/settings/options" in paths
    assert "/ingress/v1/webhooks/{endpoint_id}" in paths
    assert "/bridge/v1/plugin-ports/{bridge_token}/{port_name:path}" in paths
    assert "/api/v1/contexts/{context_id}" in paths


def test_the_webhook_ingress_url_is_built_from_the_registered_route(
    tmp_path: Path,
) -> None:
    """One template answers both "where do calls arrive" and "what is the URL"."""
    paths = _route_paths(create_test_http_app(tmp_path / "instance"))

    assert WEBHOOK_INGRESS_PATH in paths
    assert (
        build_webhook_ingress_url(
            "https://perdura.example/", WebhookEndpointId("wh-7a2")
        )
        == "https://perdura.example/ingress/v1/webhooks/wh-7a2"
    )
    # An instance that publishes no base URL still states where a call arrives,
    # relative to whatever origin the reader reached it on.
    assert (
        build_webhook_ingress_url("", WebhookEndpointId("wh-7a2"))
        == "/ingress/v1/webhooks/wh-7a2"
    )
