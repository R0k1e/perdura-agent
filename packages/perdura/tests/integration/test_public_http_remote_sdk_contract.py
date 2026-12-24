from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    RequestValidationDetail,
)


@pytest.mark.asyncio
async def test_remote_sdk_calls_only_the_public_api_plane() -> None:
    requests: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(404, json={"detail": "contract probe"})

    async with Client.connect(
        "http://perdura.test",
        transport=httpx.MockTransport(respond),
    ) as client:
        await client.contexts.create(
            ContextCreateRequest(
                instructions="Public SDK contract probe",
                spec=ContextCreateSpec(model_id="contract-model", mcp_servers=[]),
            ),
            idempotency_key=IdempotencyKey("contract-run"),
        )

    request_paths = [request.url.path for request in requests]
    assert request_paths, (
        "perdura.sdk.Client.contexts.create: expected one observable HTTP request; "
        f"captured_requests={requests!r}"
    )
    assert all(path.startswith("/api/v1/") for path in request_paths), (
        "perdura.sdk.Client: every remote capability must call the Public API plane; "
        f"request_paths={request_paths!r}"
    )


_OLD_OPERATIONS = (
    ("POST", "/jobs"),
    ("POST", "/v1/runs"),
    ("POST", "/v1/webhooks/test-endpoint:ingest"),
    ("POST", "/files/upload"),
    ("POST", "/webhook/test-endpoint"),
    ("POST", "/api/plugin-ports/test-binding/test-port"),
    ("GET", "/api/health"),
    ("GET", "/api/plugins/catalog"),
    ("GET", "/api/settings/options"),
    ("GET", "/api/product/update-summary"),
    ("GET", "/dashboard/jobs"),
    ("GET", "/setup/status"),
    ("GET", "/plugin-assets/test-plugin/index.html"),
)
_SCHEMA_ENDPOINTS = {
    "/api/v1/openapi.json": "/api/v1/",
    "/ui-api/v1/openapi.json": "/ui-api/v1/",
    "/ingress/v1/openapi.json": "/ingress/v1/",
    "/bridge/v1/openapi.json": "/bridge/v1/",
    "/host/openapi.json": None,
}


async def _open_app_observation(root: Path) -> JsonObject:
    """One app: its Public OpenAPI, then one opened Host's route and schema reads."""
    root.mkdir(parents=True, exist_ok=True)
    app = create_test_http_app(root / "instance")
    public_schema = app.openapi()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            follow_redirects=False,
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            old_routes = {}
            for method, path in _OLD_OPERATIONS:
                response = await client.request(method, path)
                old_routes[f"{method} {path}"] = {
                    "status": response.status_code,
                    "succeeds_or_redirects": response.is_success
                    or response.is_redirect,
                }
            schemas = {
                endpoint: (await client.get(endpoint)).json()
                for endpoint in _SCHEMA_ENDPOINTS
            }
            permission_refusals = {}
            for field, value in (
                ("owner_context_id", "caller-owner"),
                ("goal_epoch", 17),
            ):
                response = await client.post(
                    "/api/v1/contexts",
                    json={
                        "instructions": "refuse caller-stamped permissions",
                        "spec": {
                            "model_id": "fixture",
                            "mcp_servers": [],
                            "permissions": {
                                "rules": [
                                    {
                                        "object": {
                                            "kind": "context",
                                            "instance_id": "fixture-instance",
                                            "context_id": "fixture-target",
                                        },
                                        "level": "read",
                                        "lifetime": "task",
                                        field: value,
                                    }
                                ]
                            },
                        },
                    },
                    headers={
                        "X-Request-ID": f"permission-{field}",
                        "Idempotency-Key": f"permission-{field}",
                    },
                )
                permission_refusals[field] = {
                    "status": response.status_code,
                    "problem": response.json(),
                }
    return validate_json_object_projection(
        {
            "public_schema": public_schema,
            "old_routes": old_routes,
            "schemas": schemas,
            "permission_refusals": permission_refusals,
        },
        location="public HTTP observation",
    )


async def _opened_app(module_temp_root: Path) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "public-http-app",
        lambda attempt_root: _open_app_observation(attempt_root),
    )


@pytest.mark.anyio
@pytest.mark.xdist_group("public-http-app")
async def test_public_http_refuses_caller_stamped_permission_authority(
    module_temp_root: Path,
) -> None:
    refusals = (await _opened_app(module_temp_root))["permission_refusals"]
    assert isinstance(refusals, dict)
    for observed in refusals.values():
        assert observed["status"] == 400
        problem = observed["problem"]["detail"]
        assert problem["code"] == "validation"
        detail = RequestValidationDetail.model_validate(problem["detail"])
        assert any(issue.category == "extra_forbidden" for issue in detail.issues)


@pytest.mark.anyio
@pytest.mark.xdist_group("public-http-app")
async def test_old_http_routes_fail_without_redirecting(module_temp_root: Path) -> None:
    old_routes = (await _opened_app(module_temp_root))["old_routes"]
    assert isinstance(old_routes, dict)
    violations = {
        operation: route["status"]
        for operation, route in old_routes.items()
        if route["succeeds_or_redirects"]
    }
    assert violations == {}, (
        "Perdura HTTP host: old routes must fail closed without redirects; "
        f"successful_or_redirecting_operations={violations!r}"
    )


@pytest.mark.anyio
@pytest.mark.xdist_group("public-http-app")
async def test_public_openapi_contains_only_public_api_operations(
    module_temp_root: Path,
) -> None:
    schema = (await _opened_app(module_temp_root))["public_schema"]
    assert isinstance(schema, dict)
    paths = tuple(schema["paths"])

    assert paths, (
        "Perdura Public OpenAPI: expected published programming operations; "
        f"schema_title={schema.get('info', {}).get('title')!r}"
    )
    non_public_paths = sorted(path for path in paths if not path.startswith("/api/v1/"))
    assert non_public_paths == [], (
        "Perdura Public OpenAPI: Dashboard, Ingress, Bridge, host, and legacy routes "
        f"must be absent; non_public_paths={non_public_paths!r}"
    )


@pytest.mark.anyio
@pytest.mark.xdist_group("public-http-app")
async def test_each_http_plane_publishes_only_its_own_schema(
    module_temp_root: Path,
) -> None:
    schemas = (await _opened_app(module_temp_root))["schemas"]
    assert isinstance(schemas, dict)

    for endpoint, prefix in _SCHEMA_ENDPOINTS.items():
        paths = tuple(schemas[endpoint]["paths"])
        assert paths, f"{endpoint}: expected a non-empty plane schema"
        if prefix is not None:
            assert all(path.startswith(prefix) for path in paths), (
                f"{endpoint}: found cross-plane paths={paths!r}"
            )

    host_paths = tuple(schemas["/host/openapi.json"]["paths"])
    assert all(
        not path.startswith(("/api/v1/", "/ui-api/v1/", "/ingress/v1/", "/bridge/v1/"))
        for path in host_paths
    )


pytestmark = pytest.mark.contract_family("public.api")
