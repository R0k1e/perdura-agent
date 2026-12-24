from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from perdura.api.http.dashboard.contexts import router
from perdura.api.http.deps import get_application_services
from perdura.app.application_boundary import BoundarySourcePlane, MutationCallContext
from perdura.contracts.dashboard.context_metadata import (
    DashboardContextMetadataPatchRequest,
    DashboardContextMetadataView,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, RequestId
from returns.result import Success


class _DashboardContexts:
    def __init__(self) -> None:
        self.metadata_calls: list[
            tuple[MutationCallContext, ContextId, DashboardContextMetadataPatchRequest]
        ] = []

    async def patch_metadata(
        self,
        context: MutationCallContext,
        context_id: ContextId,
        request: DashboardContextMetadataPatchRequest,
    ) -> Success[DashboardContextMetadataView]:
        self.metadata_calls.append((context, context_id, request))
        return Success(
            DashboardContextMetadataView(
                context_id=context_id,
                title=request.title or "Current title",
                instructions="Current goal",
                revision=request.expected_revision + 1,
            )
        )


def _app(contexts: _DashboardContexts) -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    services = SimpleNamespace(contexts=contexts)
    app.dependency_overrides[get_application_services] = lambda: services
    return app


def test_dashboard_context_metadata_patch_forwards_identity_and_idempotency() -> None:
    contexts = _DashboardContexts()
    with TestClient(_app(contexts)) as client:
        response = client.patch(
            "/ui-api/v1/contexts/context-1",
            json={"expected_revision": 3, "title": "Investigate"},
            headers={
                "Idempotency-Key": "context-metadata-1",
                "X-Request-ID": "request-context-metadata",
            },
        )

    assert response.status_code == 200
    assert response.json() == {
        "context_id": "context-1",
        "title": "Investigate",
        "instructions": "Current goal",
        "revision": 4,
        "title_source": "unknown",
    }
    assert len(contexts.metadata_calls) == 1
    call, context_id, request = contexts.metadata_calls[0]
    assert context_id == ContextId("context-1")
    assert request == DashboardContextMetadataPatchRequest(
        expected_revision=3, title="Investigate"
    )
    assert call.call.request_id == RequestId("request-context-metadata")
    assert call.call.source_plane is BoundarySourcePlane.DASHBOARD
    assert call.idempotency_key == IdempotencyKey("context-metadata-1")


def test_dashboard_context_metadata_patch_forwards_a_goal() -> None:
    contexts = _DashboardContexts()
    with TestClient(_app(contexts)) as client:
        response = client.patch(
            "/ui-api/v1/contexts/context-1",
            json={"expected_revision": 3, "instructions": "A revised goal"},
            headers={
                "Idempotency-Key": "context-goal-1",
                "X-Request-ID": "request-context-goal",
            },
        )

    assert response.status_code == 200
    call, context_id, request = contexts.metadata_calls[0]
    assert context_id == ContextId("context-1")
    assert request == DashboardContextMetadataPatchRequest(
        expected_revision=3, instructions="A revised goal"
    )
    assert call.idempotency_key == IdempotencyKey("context-goal-1")


def test_dashboard_context_metadata_patch_requires_idempotency_key() -> None:
    contexts = _DashboardContexts()
    with TestClient(_app(contexts), raise_server_exceptions=False) as client:
        response = client.patch(
            "/ui-api/v1/contexts/context-1",
            json={"expected_revision": 0, "title": "Updated"},
        )

    assert response.status_code == 422
    assert contexts.metadata_calls == []
