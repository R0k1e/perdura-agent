from __future__ import annotations

from typing import Annotated

import pytest
from fastapi import Body, Cookie, Depends, FastAPI, Header, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from perdura.api.http.boundary import (
    mutation_call_context,
    request_call_context,
    request_validation_problem_response,
)
from perdura.api.http.dashboard.settings import router as settings_router
from perdura.api.http.deps import get_application_services
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.public.problem import RemoteProblemEnvelope
from pydantic import BaseModel, Field
from starlette.requests import Request


class _ValidationPayload(BaseModel):
    args: dict[str, int]


class _NestedValidationItem(BaseModel):
    count: int = Field(alias="itemCount")
    private: dict[str, int] = Field(alias="privateMap")


class _AliasedValidationBody(BaseModel):
    records: list[_NestedValidationItem] = Field(alias="recordList")


def _validation_leaf_dependency(
    query_count: Annotated[int, Query(alias="query-count")],
    header_count: Annotated[int, Header(alias="X-Probe-Count")],
) -> None:
    del query_count, header_count


def _validation_parent_dependency(
    leaf: Annotated[None, Depends(_validation_leaf_dependency)],
    payload: Annotated[
        _AliasedValidationBody, Body(embed=True, alias="requestPayload")
    ],
    cookie_count: Annotated[int, Cookie(alias="client-count")],
) -> None:
    del leaf, payload, cookie_count


def _nested_validation_endpoint(
    record_id: int,
    parent: Annotated[None, Depends(_validation_parent_dependency)],
) -> None:
    del record_id, parent


def _validation_endpoint(payload: _ValidationPayload) -> None:
    del payload


def _request(headers: dict[str, str] | None = None) -> Request:
    encoded = [
        (name.lower().encode("ascii"), value.encode("ascii"))
        for name, value in (headers or {}).items()
    ]
    return Request({"type": "http", "headers": encoded})


def test_request_context_validates_every_authenticated_and_trace_value() -> None:
    request = _request(
        {
            "X-Request-ID": "request-1",
            "Idempotency-Key": "operation-1",
            "traceparent": ("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0be902b7-01"),
            "tracestate": "vendor=value",
        }
    )
    request.state.principal_id = "principal-1"
    request.state.capabilities = ("jobs:write", "channels:read")

    context = request_call_context(
        request,
        source_plane=BoundarySourcePlane.PUBLIC,
    )

    assert context.source_plane is BoundarySourcePlane.PUBLIC
    assert str(context.principal_id) == "principal-1"
    assert {str(item) for item in context.capabilities} == {
        "jobs:write",
        "channels:read",
    }
    assert context.trace_context.tracestate == "vendor=value"


@given(st.sampled_from(("", " ", "\t", "\x1f", " operation-1", "operation-1 ")))
def test_mutation_context_rejects_blank_or_control_idempotency_key(value: str) -> None:
    request = _request(
        {
            "X-Request-ID": "request-1",
            "Idempotency-Key": value,
        }
    )

    with pytest.raises(HTTPException) as raised:
        mutation_call_context(
            request,
            idempotency_key=value,
            source_plane=BoundarySourcePlane.PUBLIC,
        )

    assert raised.value.status_code == 400


def test_query_context_does_not_parse_mutation_identity() -> None:
    request = _request({"X-Request-ID": "request-1", "Idempotency-Key": " invalid "})

    context = request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)

    assert context.request_id == "request-1"


def test_fastapi_missing_mutation_header_uses_canonical_validation_400() -> None:
    request = _request({"X-Request-ID": "request-1"})
    error = RequestValidationError(
        [
            {
                "type": "missing",
                "loc": ("header", "Idempotency-Key"),
                "msg": "Field required",
                "input": None,
            }
        ]
    )

    response = request_validation_problem_response(request, error)

    assert response.status_code == 400
    problem = RemoteProblemEnvelope.model_validate_json(response.body).detail
    assert problem.code == "validation"
    assert problem.request_id == "request-1"
    assert problem.message == "Idempotency-Key must be a non-empty string."


@pytest.mark.parametrize(
    ("principal", "capabilities"),
    (
        ("", ()),
        (" principal-1", ()),
        ("principal-1 ", ()),
        (7, ()),
        (None, "jobs:write"),
        (None, ("jobs:write", "")),
        (None, (" jobs:write",)),
        (None, ("jobs:write ",)),
        (None, ("jobs:write", 7)),
    ),
)
def test_request_context_fails_closed_on_invalid_authenticated_state(
    principal: object,
    capabilities: object,
) -> None:
    request = _request({"X-Request-ID": "request-1"})
    if principal is not None:
        request.state.principal_id = principal
    request.state.capabilities = capabilities

    with pytest.raises(HTTPException) as raised:
        request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)

    assert raised.value.status_code == 400


@pytest.mark.parametrize("request_id", (" request-1", "request-1 ", "\trequest-1"))
def test_request_context_rejects_noncanonical_request_id(request_id: str) -> None:
    request = _request({"X-Request-ID": request_id})

    with pytest.raises(HTTPException) as raised:
        request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)

    assert raised.value.status_code == 400


@pytest.mark.parametrize(
    ("traceparent", "tracestate"),
    (
        ("invalid", None),
        ("ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0be902b7-01", None),
        ("00-00000000000000000000000000000000-00f067aa0be902b7-01", None),
        (None, "vendor=value"),
        (
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0be902b7-01",
            "vendor=value,vendor=duplicate",
        ),
    ),
)
def test_request_context_rejects_malformed_w3c_trace_headers(
    traceparent: str | None,
    tracestate: str | None,
) -> None:
    headers = {"X-Request-ID": "request-1"}
    if traceparent is not None:
        headers["traceparent"] = traceparent
    if tracestate is not None:
        headers["tracestate"] = tracestate
    request = _request(headers)

    with pytest.raises(HTTPException) as raised:
        request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)

    assert raised.value.status_code == 400


@given(st.text(min_size=1, max_size=40))
def test_validation_projection_does_not_depend_on_private_error_values(
    private: str,
) -> None:
    request = _request({"X-Request-ID": "safe-validation"})
    request.scope["route"] = APIRoute(
        "/validation", _validation_endpoint, methods=["POST"]
    )
    bodies = []
    for value in ("first-private-value", "private_" + private):
        error = RequestValidationError(
            [
                {
                    "type": "private_category_" + value,
                    "loc": ("body", "args", value),
                    "msg": value,
                    "input": {"api_key": value},
                    "ctx": {"error": ValueError(value)},
                }
            ]
        )
        response = request_validation_problem_response(request, error)
        assert response.status_code == 400
        bodies.append(response.body)
    assert bodies[0] == bodies[1]
    problem = RemoteProblemEnvelope.model_validate_json(bodies[0]).detail
    assert problem.detail is not None
    assert problem.detail.model_dump(mode="json") == {
        "refusal": "request_validation",
        "issues": [{"location": ["body", "args", "*"], "category": "value_error"}],
    }


def test_nested_dependency_validation_preserves_declared_aliases_and_redacts_private_values() -> (
    None
):
    app = FastAPI()
    app.add_api_route(
        "/nested-validation/{record_id}", _nested_validation_endpoint, methods=["POST"]
    )
    app.add_exception_handler(
        RequestValidationError, request_validation_problem_response
    )
    bodies = []
    with TestClient(app, headers={"X-Request-ID": "nested-validation"}) as client:
        for private in ("first-private-value", "second-private-value"):
            response = client.post(
                f"/nested-validation/{private}",
                params={"query-count": private},
                headers={"X-Probe-Count": private, "Cookie": f"client-count={private}"},
                json={
                    "requestPayload": {
                        "recordList": [
                            {"itemCount": private, "privateMap": {private: private}}
                        ]
                    }
                },
            )
            assert response.status_code == 400, response.text
            bodies.append(response.content)
    assert bodies[0] == bodies[1]
    problem = RemoteProblemEnvelope.model_validate_json(bodies[0]).detail
    assert problem.detail is not None
    issues = problem.detail.model_dump(mode="json")["issues"]
    assert {tuple(issue["location"]) for issue in issues} == {
        ("path", "record_id"),
        ("query", "query-count"),
        ("header", "X-Probe-Count"),
        ("cookie", "client-count"),
        ("body", "requestPayload", "recordList", 0, "itemCount"),
        ("body", "requestPayload", "recordList", 0, "privateMap", "*"),
    }


@pytest.mark.parametrize(
    ("patch", "named"),
    [
        ({"execution": {"seed": "x"}}, "body.execution.seed (int_parsing)"),
        ({"profile": {"user_timezone": 1}}, "body.profile.user_timezone (string_type)"),
        (
            {"diagnostics": {"trace_enabled": "x"}},
            "body.diagnostics.trace_enabled (bool_parsing)",
        ),
    ],
)
def test_a_refused_settings_patch_names_the_field(
    patch: dict[str, object], named: str
) -> None:
    app = FastAPI()
    app.include_router(settings_router)
    app.dependency_overrides[get_application_services] = lambda: None
    app.add_exception_handler(
        RequestValidationError, request_validation_problem_response
    )
    with TestClient(app, headers={"X-Request-ID": "settings-patch"}) as client:
        response = client.patch(
            "/ui-api/v1/settings/instance",
            json=patch,
            headers={"Idempotency-Key": "settings-patch"},
        )
    assert response.status_code == 400, response.text
    assert named in response.json()["detail"]["message"]


def test_validation_projection_handles_shared_and_cyclic_dependency_metadata() -> None:
    route = APIRoute(
        "/nested-validation/{record_id}", _nested_validation_endpoint, methods=["POST"]
    )
    parent = route.dependant.dependencies[0]
    parent.dependencies.append(route.dependant)
    route.dependant.dependencies.append(parent)
    request = _request({"X-Request-ID": "dependency-identity"})
    request.scope["route"] = route
    error = RequestValidationError(
        [
            {
                "type": "int_parsing",
                "loc": ("query", "query-count"),
                "msg": "Private input",
                "input": "private-value",
            }
        ]
    )
    response = request_validation_problem_response(request, error)
    assert response.status_code == 400
    problem = RemoteProblemEnvelope.model_validate_json(response.body).detail
    assert problem.detail is not None
    assert problem.detail.model_dump(mode="json")["issues"] == [
        {"location": ["query", "query-count"], "category": "int_parsing"}
    ]
