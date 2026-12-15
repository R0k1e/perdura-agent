from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from functools import cache

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.routing import iter_route_contexts
from starlette.applications import Starlette

from .boundary import request_validation_problem_response
from .dashboard.authentication import DASHBOARD_COOKIE_NAME
from .deps import RequestIdMiddleware
from .plane_policy import (
    HTTP_PLANE_POLICIES,
    HttpPlaneAuthMode,
    HttpPlanePolicyMiddleware,
)
from .router_catalog import PLANE_ROUTERS, PLANE_ROUTES, HttpPlane
from .streaming import LiveStreamLifetime
from .transport_authority import HttpTransportAuthorityReader

# Where each non-public plane serves its document; the public plane is FastAPI's
# own openapi_url.
PLANE_SCHEMA_PATHS: dict[HttpPlane, str] = {
    HttpPlane.DASHBOARD: "/ui-api/v1/openapi.json",
    HttpPlane.INGRESS: "/ingress/v1/openapi.json",
    HttpPlane.BRIDGE: "/bridge/v1/openapi.json",
    HttpPlane.HOST: "/host/openapi.json",
}


@cache
def plane_openapi_schema(plane: HttpPlane) -> dict[str, object]:
    """The plane's OpenAPI document, a pure function of the constant route table.

    Built on first read and shared by every app of the process.
    """
    schema = get_openapi(
        title=f"Perdura {plane.value.title()} HTTP API",
        version="1",
        routes=list(PLANE_ROUTES[plane]),
    )
    if HTTP_PLANE_POLICIES[plane].auth_mode is HttpPlaneAuthMode.BEARER:
        schema.setdefault("components", {}).setdefault("securitySchemes", {})[
            "InstanceOperatorToken"
        ] = {"type": "http", "scheme": "bearer"}
        schema["security"] = [{"InstanceOperatorToken": []}]
        if plane is HttpPlane.DASHBOARD:
            schema["components"]["securitySchemes"]["DashboardSession"] = {
                "type": "apiKey",
                "in": "cookie",
                "name": DASHBOARD_COOKIE_NAME,
                "description": (
                    "The cookie name ends with an underscore and the port "
                    "the browser used to reach the Host."
                ),
            }
            schema["security"].append({"DashboardSession": []})
    return schema


def plane_openapi_document(plane: HttpPlane) -> str:
    return (
        json.dumps(
            plane_openapi_schema(plane), ensure_ascii=False, indent=2, sort_keys=True
        )
        + "\n"
    )


class _PerduraApplication(FastAPI):
    def openapi(self) -> dict[str, object]:
        return plane_openapi_schema(HttpPlane.PUBLIC)


def _plane_schema_endpoint(plane: HttpPlane) -> Callable[[], dict[str, object]]:
    def read_plane_schema() -> dict[str, object]:
        return plane_openapi_schema(plane)

    return read_plane_schema


def dashboard_contract_identity() -> str:
    return hashlib.sha256(
        plane_openapi_document(HttpPlane.DASHBOARD).encode("utf-8")
    ).hexdigest()


def create_app(
    *,
    lifespan_context: Callable[[Starlette], AbstractAsyncContextManager[None]],
    authority_reader: HttpTransportAuthorityReader | None = None,
) -> FastAPI:
    app = _PerduraApplication(
        title="Perdura Agent API",
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/v1/openapi.json",
        lifespan=lifespan_context,
    )
    app.state.live_stream_lifetime = LiveStreamLifetime()
    dashboard_contract = dashboard_contract_identity()
    app.state.dashboard_contract_identity = dashboard_contract
    app.add_middleware(
        HttpPlanePolicyMiddleware,
        authority_reader=authority_reader,
        dashboard_contract_identity=dashboard_contract,
    )
    app.add_middleware(RequestIdMiddleware)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(
        request: Request,
        error: RequestValidationError,
    ) -> Response:
        return request_validation_problem_response(request, error)

    for plane, routers in PLANE_ROUTERS.items():
        for router in routers:
            app.include_router(router, include_in_schema=plane is HttpPlane.PUBLIC)

    for plane, schema_path in PLANE_SCHEMA_PATHS.items():
        app.add_api_route(
            schema_path,
            _plane_schema_endpoint(plane),
            methods=["GET"],
            include_in_schema=False,
        )
    # FastAPI lazily constructs dependency and response-model adapters for
    # included routers. Complete the route table before serving requests.
    tuple(iter_route_contexts(app.routes))
    return app
