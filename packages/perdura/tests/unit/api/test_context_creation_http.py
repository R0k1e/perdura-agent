from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_lifecycle import router
from perdura.app.application_boundary import (
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    MutationCallContext,
)
from perdura.contracts.public.context_creation import (
    ContextCreated,
    ContextCreateRequest,
)
from returns.result import Failure, Result, Success


def _spec_json(**values: object) -> dict[str, object]:
    return {
        "model_id": "test-model",
        "mcp_servers": [],
        **values,
    }


def _result() -> ContextCreated:
    return ContextCreated(
        context_id="context-1", channel_id="channel-1", message_cursor="cursor-1"
    )


class _FakeCreation:
    def __init__(self, result: Result[ContextCreated, BoundaryError]) -> None:
        self._result = result
        self.requests: list[ContextCreateRequest] = []
        self.call_contexts: list[MutationCallContext] = []

    async def create(
        self,
        call_context: MutationCallContext,
        request: ContextCreateRequest,
    ) -> Result[ContextCreated, BoundaryError]:
        self.requests.append(request)
        self.call_contexts.append(call_context)
        return self._result


class _Services:
    def __init__(self, result: Result[ContextCreated, BoundaryError]) -> None:
        self.context_creation = _FakeCreation(result)


def _app(services: _Services) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = lambda: services
    return app


def test_context_creation_route_calls_application_once_and_propagates_request_id() -> (
    None
):
    services = _Services(Success(_result()))

    with TestClient(_app(services)) as client:
        response = client.post(
            "/api/v1/contexts",
            headers={
                "Idempotency-Key": "execute-request-1",
                "X-Request-ID": "request-1",
            },
            json={
                "instructions": "compute",
                "args": {"value": 2},
                "spec": _spec_json(),
            },
        )
        legacy_response = client.post(
            "/run",
            json={"instructions": "compute", "spec": _spec_json()},
        )

    assert response.status_code == 200
    assert response.json() == _result().model_dump(mode="json")
    assert legacy_response.status_code == 404
    assert len(services.context_creation.call_contexts) == 1
    assert (
        str(services.context_creation.call_contexts[0].call.request_id) == "request-1"
    )
    assert (
        services.context_creation.call_contexts[0].idempotency_key
        == "execute-request-1"
    )


def test_context_creation_route_maps_application_boundary_failure_without_domain_outcome() -> (
    None
):
    services = _Services(
        Failure(
            ForbiddenBoundaryError(
                problem=BoundaryProblem(message="The caller is not authorized.")
            )
        )
    )

    with TestClient(_app(services)) as client:
        response = client.post(
            "/api/v1/contexts",
            headers={
                "Idempotency-Key": "execute-request-2",
                "X-Request-ID": "request-2",
            },
            json={"instructions": "compute", "spec": _spec_json()},
        )

    assert response.status_code == 403
    assert response.json() == {
        "detail": {
            "code": "forbidden",
            "message": "The caller is not authorized.",
            "detail": None,
            "request_id": "request-2",
        }
    }


def test_context_creation_route_rejects_invalid_request_id_before_sdk_call() -> None:
    services = _Services(Success(_result()))

    with TestClient(_app(services)) as client:
        response = client.post(
            "/api/v1/contexts",
            headers={
                "Idempotency-Key": "execute-invalid-request",
                "X-Request-ID": " ",
            },
            json={"instructions": "compute", "spec": _spec_json()},
        )

    assert response.status_code == 400
