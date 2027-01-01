from __future__ import annotations

from typing import Any

from fastapi.openapi.utils import get_openapi
from perdura.api.http.router_catalog import PLANE_ROUTERS, HttpPlane
from perdura.contracts.public.problem import RemoteProblem


def _plane_schema(plane: HttpPlane) -> dict[str, Any]:
    # Type-boundary rationale: OpenAPI is an externally-defined recursive protocol document.
    routers = PLANE_ROUTERS[plane]
    return get_openapi(
        title=f"Perdura {plane.value.title()} HTTP API",
        version="1",
        routes=[route for router in routers for route in router.routes],
    )


def _success_schema(
    document: dict[str, Any], path: str, method: str, media_type: str
) -> dict[str, Any]:
    # Type-boundary rationale: OpenAPI is an externally-defined recursive protocol document.
    operation = document["paths"][path][method]
    schema = operation["responses"]["200"]["content"][media_type]["schema"]
    if not isinstance(schema, dict):
        raise TypeError("OpenAPI response schema must be a mapping")
    return schema


def test_dashboard_collection_responses_use_named_component_schemas() -> None:
    document = _plane_schema(HttpPlane.DASHBOARD)
    expected = {
        "/ui-api/v1/workspaces": ("get", "DashboardWorkspaceDirectoryView"),
        "/ui-api/v1/contexts/{context_id}/inferences": (
            "get",
            "DashboardInferenceListView",
        ),
        "/ui-api/v1/contexts/{context_id}/code-runs": ("get", "DashboardCodeRunPage"),
        "/ui-api/v1/contexts/{context_id}/applications": (
            "get",
            "DashboardContextApplicationListView",
        ),
        "/ui-api/v1/plugins/im/connections": (
            "get",
            "DashboardIMConnectionListResponse",
        ),
    }
    for path, (method, component_name) in expected.items():
        assert _success_schema(document, path, method, "application/json") == {
            "$ref": f"#/components/schemas/{component_name}"
        }
    for deleted_path in (
        "/ui-api/v1/runtime/usage",
        "/ui-api/v1/runtime/stats",
        "/ui-api/v1/runtime/anomalies",
        "/ui-api/v1/runtime/traces",
        "/ui-api/v1/runtime/traces/{trace_id}",
    ):
        assert deleted_path not in document["paths"]


def test_dashboard_operations_declare_the_application_problem_contract() -> None:
    document = _plane_schema(HttpPlane.DASHBOARD)
    problem_statuses = {
        "400",
        "401",
        "403",
        "404",
        "409",
        "429",
        "500",
        "503",
        "504",
    }
    envelope_reference = {"$ref": "#/components/schemas/RemoteProblemEnvelope"}
    undeclared = [
        (path, method, sorted(problem_statuses - set(operation["responses"])))
        for path, path_item in document["paths"].items()
        for method, operation in path_item.items()
        if not problem_statuses <= set(operation["responses"])
    ]

    assert undeclared == []
    assert "RemoteProblem" in document["components"]["schemas"]
    assert "RemoteProblemEnvelope" in document["components"]["schemas"]
    saturation = document["components"]["schemas"]["PlaneSaturationDetail"]
    assert saturation["properties"]["refusal"]["const"] == "plane_saturation"
    assert set(saturation["required"]) == {
        "refusal",
        "plane",
        "budget",
        "limit",
    }
    remote_detail = document["components"]["schemas"]["RemoteProblem"]["properties"][
        "detail"
    ]
    assert all(
        schema.get("$ref")
        != "#/components/schemas/perdura__primitive__json__JsonValue-Output"
        for schema in remote_detail.get("anyOf", [])
    )
    detail_union = next(
        schema for schema in remote_detail.get("anyOf", []) if "oneOf" in schema
    )
    assert any(
        schema.get("$ref") == "#/components/schemas/ApplicationProblemDetail"
        for schema in detail_union["oneOf"]
    )
    assert detail_union["discriminator"]["propertyName"] == "refusal"
    for path_item in document["paths"].values():
        for operation in path_item.values():
            for status in sorted(problem_statuses):
                content = operation["responses"][status]["content"]
                assert content["application/json"]["schema"] == envelope_reference


def test_dashboard_sse_responses_publish_payload_component_schemas() -> None:
    document = _plane_schema(HttpPlane.DASHBOARD)
    expected = {
        ("/ui-api/v1/events/stream", "post"): "DashboardEventTransportFrame",
        ("/ui-api/v1/projections/events", "get"): "DashboardProjectionEvent",
        (
            "/ui-api/v1/contexts/{context_id}/projections/events",
            "get",
        ): "DashboardProjectionEvent",
        ("/ui-api/v1/plugins/{name}/im/session-events/{session_id}", "get"): (
            "DashboardIMSetupSessionStatusView"
        ),
    }
    for (path, method), component_name in expected.items():
        assert _success_schema(document, path, method, "text/event-stream") == {
            "$ref": f"#/components/schemas/{component_name}"
        }
    event_schema = document["components"]["schemas"]["DashboardProjectionEvent"]
    assert set(event_schema["properties"]) == {
        "kind",
        "context_id",
        "inference_id",
        "families",
        "cursor",
    }
    assert set(event_schema["required"]) == {"kind", "families"}


def test_remote_problem_detail_discriminator_preserves_application_wire_shapes() -> (
    None
):
    problem = RemoteProblem.model_validate(
        {
            "code": "not_found",
            "message": "Context is absent.",
            "detail": {"context_id": "context-1"},
            "request_id": "request-1",
        }
    )
    assert problem.model_dump(mode="json")["detail"] == {"context_id": "context-1"}

    text_detail = RemoteProblem.model_validate(
        {
            "code": "validation",
            "message": "Invalid input.",
            "detail": "field is invalid",
            "request_id": "request-2",
        }
    )
    assert text_detail.model_dump(mode="json")["detail"] == "field is invalid"


def test_plugin_im_contract_publishes_its_existing_contract_schema() -> None:
    document = _plane_schema(HttpPlane.DASHBOARD)
    assert _success_schema(
        document,
        "/ui-api/v1/plugins/{name}/im/contract",
        "get",
        "application/json",
    ) == {"$ref": "#/components/schemas/DashboardIMSetupContractView"}


def test_first_run_setup_exposes_no_gateway_http_authority() -> None:
    document = _plane_schema(HttpPlane.DASHBOARD)
    setup_paths = {
        path for path in document["paths"] if path.startswith("/ui-api/v1/setup/")
    }

    assert setup_paths == {
        "/ui-api/v1/setup/config",
        "/ui-api/v1/setup/complete",
        "/ui-api/v1/setup/provider/test",
        "/ui-api/v1/setup/status",
    }


def test_user_lifecycle_paths_are_workspaces_not_contexts() -> None:
    public = _plane_schema(HttpPlane.PUBLIC)
    dashboard = _plane_schema(HttpPlane.DASHBOARD)
    for document, prefix in (
        (public, "/api/v1"),
        (dashboard, "/ui-api/v1"),
    ):
        for path in (
            f"{prefix}/workspaces",
            f"{prefix}/workspaces/{{workspace_id}}/lifecycle",
            f"{prefix}/workspaces/{{workspace_id}}:archive",
            f"{prefix}/workspaces/{{workspace_id}}:restore",
            f"{prefix}/workspaces/{{workspace_id}}:delete",
        ):
            assert path in document["paths"]
        for path in (
            f"{prefix}/contexts/{{context_id}}/lifecycle",
            f"{prefix}/contexts/{{context_id}}:close",
            f"{prefix}/contexts/{{context_id}}:reopen",
            f"{prefix}/contexts/{{context_id}}:delete",
        ):
            assert path not in document["paths"]
    assert "get" not in dashboard["paths"]["/ui-api/v1/contexts"]


def test_public_collection_responses_use_named_component_schemas() -> None:
    document = _plane_schema(HttpPlane.PUBLIC)
    expected = {
        "/api/v1/filesystem/directories": ("get", "BackendDirectoryLevel"),
        "/api/v1/workspaces": ("get", "PublicWorkspaceListView"),
        "/api/v1/contexts/{context_id}/channels": ("get", "ChannelListResponse"),
        "/api/v1/contexts/{context_id}/files/tree": ("get", "FilesystemTreeView"),
        "/api/v1/contexts/{context_id}/events": ("get", "ContextEventListResponse"),
        "/api/v1/contexts/{context_id}/events/unreadable": (
            "get",
            "UnreadableContextEventListResponse",
        ),
        "/api/v1/contexts/{context_id}/events/activity": (
            "get",
            "EventActivityListResponse",
        ),
        "/api/v1/contexts/{context_id}/events/schedule": (
            "get",
            "EventScheduleListResponse",
        ),
    }
    for path, (method, component_name) in expected.items():
        assert _success_schema(document, path, method, "application/json") == {
            "$ref": f"#/components/schemas/{component_name}"
        }


def test_public_schema_keeps_execution_identities_out_of_transitive_dtos() -> None:
    document = _plane_schema(HttpPlane.PUBLIC)
    execution_identity_fields = {
        "run_id",
        "owner_run_id",
        "origin_run_id",
        "source_run_id",
        "registered_by_run_id",
        "inference_id",
        "owner_inference_id",
        "origin_inference_id",
        "source_inference_id",
        "registered_by_inference_id",
    }
    leaked = {
        f"{name}.{field}"
        for name, schema in document["components"]["schemas"].items()
        for field in schema.get("properties", {})
        if field in execution_identity_fields
        or (name == "ContextFileWrite" and field == "step_id")
    }
    assert leaked == set()


def test_public_stream_and_binary_responses_have_runtime_schema() -> None:
    document = _plane_schema(HttpPlane.PUBLIC)
    expected_streams = {
        "/api/v1/contexts/{context_id}/channels/{channel_id}/events": "ChannelEvent",
    }
    for path, component in expected_streams.items():
        assert _success_schema(document, path, "get", "text/event-stream") == {
            "$ref": f"#/components/schemas/{component}"
        }
    for path in (
        "/api/v1/contexts/{context_id}/files/content",
        "/api/v1/contexts/{context_id}/resources/{resource_id}",
    ):
        assert _success_schema(document, path, "get", "application/octet-stream") == {
            "type": "string",
            "format": "binary",
        }


def test_plaintext_secret_reply_exists_only_on_dashboard_plane() -> None:
    path = "/ui-api/v1/contexts/{context_id}/channels/messages/respond-secret"
    dashboard = _plane_schema(HttpPlane.DASHBOARD)
    public = _plane_schema(HttpPlane.PUBLIC)

    assert path in dashboard["paths"]
    assert path not in public["paths"]
    operation = dashboard["paths"][path]["post"]
    assert operation["operationId"] == "dashboard_interactions.respond_secret"
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DashboardSecretInteractionReply"
    }
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DashboardInteractionResult"
    }


def test_every_request_driven_http_mutation_publishes_required_idempotency_header() -> (
    None
):
    documents = {
        HttpPlane.DASHBOARD: _plane_schema(HttpPlane.DASHBOARD),
        HttpPlane.PUBLIC: _plane_schema(HttpPlane.PUBLIC),
        HttpPlane.BRIDGE: _plane_schema(HttpPlane.BRIDGE),
    }
    read_only_post_operations = {
        (HttpPlane.DASHBOARD, "/ui-api/v1/health/check", "post"),
        (HttpPlane.DASHBOARD, "/ui-api/v1/activity/query", "post"),
        (HttpPlane.DASHBOARD, "/ui-api/v1/contexts/{context_id}/files/links", "post"),
        (HttpPlane.DASHBOARD, "/ui-api/v1/events/stream", "post"),
        (
            HttpPlane.BRIDGE,
            "/bridge/v1/plugin-ports/{bridge_token}/{port_name}",
            "post",
        ),
    }
    operations = [
        (plane, path, method)
        for plane, document in documents.items()
        for path, path_item in document["paths"].items()
        for method in path_item
        if method != "get" and (plane, path, method) not in read_only_post_operations
    ]

    for plane, path, method in operations:
        operation = documents[plane]["paths"][path][method]
        matching = [
            parameter
            for parameter in operation.get("parameters", [])
            if parameter.get("in") == "header"
            and parameter.get("name") == "Idempotency-Key"
        ]
        assert matching == [
            {
                "name": "Idempotency-Key",
                "in": "header",
                "required": True,
                "schema": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "title": "Idempotency-Key",
                },
            }
        ]

    for plane, path, method in read_only_post_operations:
        operation = documents[plane]["paths"][path][method]
        assert all(
            parameter.get("name") != "Idempotency-Key"
            for parameter in operation.get("parameters", [])
        )


def test_all_five_http_plane_schemas_have_disjoint_paths() -> None:
    plane_paths = {plane: set(_plane_schema(plane)["paths"]) for plane in HttpPlane}
    duplicate_owners = {
        path: tuple(
            plane.value for plane, paths in plane_paths.items() if path in paths
        )
        for paths in plane_paths.values()
        for path in paths
        if sum(path in candidate_paths for candidate_paths in plane_paths.values()) > 1
    }

    assert duplicate_owners == {}
    assert all(path.startswith("/api/v1/") for path in plane_paths[HttpPlane.PUBLIC])
    assert all(
        path.startswith("/ui-api/v1/") for path in plane_paths[HttpPlane.DASHBOARD]
    )
    assert all(
        path.startswith("/ingress/v1/") for path in plane_paths[HttpPlane.INGRESS]
    )
    assert all(path.startswith("/bridge/v1/") for path in plane_paths[HttpPlane.BRIDGE])
    assert plane_paths[HttpPlane.HOST]
    assert not any(
        path.startswith(("/api/v1/", "/ui-api/v1/", "/ingress/v1/", "/bridge/v1/"))
        for path in plane_paths[HttpPlane.HOST]
    )


def test_bridge_plugin_port_operations_are_generated_client_ready() -> None:
    document = _plane_schema(HttpPlane.BRIDGE)
    path = "/bridge/v1/plugin-ports/{bridge_token}/{port_name}"
    operation = document["paths"][path]["post"]
    assert operation["operationId"] == "bridge_ports.call"
    assert (
        operation["requestBody"]["content"]["application/json"]["schema"]["type"]
        == "object"
    )


def test_public_empty_container_defaults_are_explicit_for_sdk_generation() -> None:
    document = _plane_schema(HttpPlane.PUBLIC)
    components = document["components"]["schemas"]
    ambiguous: list[str] = []

    for schema_name, schema in components.items():
        if not isinstance(schema, dict):
            continue
        required = set(schema.get("required", []))
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            continue
        for field_name, field_schema in properties.items():
            if field_name in required or not isinstance(field_schema, dict):
                continue
            if field_schema.get("type") not in {"array", "object"}:
                continue
            if "default" not in field_schema:
                ambiguous.append(f"{schema_name}.{field_name}")

    assert ambiguous == []


def test_each_plane_documents_request_validation_as_a_canonical_client_problem() -> (
    None
):
    envelope = {"$ref": "#/components/schemas/RemoteProblemEnvelope"}
    for plane in HttpPlane:
        document = _plane_schema(plane)
        for item in document.get("paths", {}).values():
            for operation in item.values():
                responses = operation["responses"]
                if "400" not in responses:
                    continue
                assert (
                    responses["400"]["content"]["application/json"]["schema"]
                    == envelope
                )
                assert (
                    responses["4XX"]["content"]["application/json"]["schema"]
                    == envelope
                )
        detail = (
            document.get("components", {})
            .get("schemas", {})
            .get("RequestValidationDetail")
        )
        if detail is not None:
            assert detail["properties"]["refusal"]["const"] == "request_validation"
