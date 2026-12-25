"""Native Context observability uses the authorized shared computation."""

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext, long_context
from helpers.long_context_reads import LongContextObservabilityReads
from helpers.upgraded_history import upgraded_state
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.dashboard.observability import router
from perdura.api.http.deps import get_application_services
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider

pytestmark = pytest.mark.contract_family("public.api")


def _client() -> TestClient:
    fixture = long_context(
        runs=2,
        steps_per_run=4,
        messages_per_run=3,
    )
    first, second = fixture.state.runs
    state = fixture.state.model_copy(
        update={"runs": (first.model_copy(update={"phase": RunPhase.FAILED}), second)}
    )

    class Services:
        diagnostics = DiagnosticsQueries(
            ObservabilityQueryProvider(
                LongContextObservabilityReads(
                    LongContext(upgraded_state(state), fixture.log)
                )
            )
        )

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    return TestClient(app, headers={"X-Request-ID": "context-observability"})


def test_route_answers_the_unwrapped_native_owner_view() -> None:
    with _client() as client:
        response = client.get(f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/observability")
    assert response.status_code == 200, response.text
    assert response.json()["context_id"] == str(LONG_CONTEXT_ID)


def test_context_summary_aggregates_all_and_only_its_inferences() -> None:
    with _client() as client:
        response = client.get(f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/observability")
    assert response.status_code == 200
    result = response.json()
    assert (
        result["inference_count"],
        result["code_run_count"],
        result["failed_inference_count"],
    ) == (2, 8, 1)
    assert [run["inference_id"] for run in result["inferences"]] == ["run-0", "run-1"]
    # The last Run a stopped Host left running goes on, as a v0.1.4 restart did.
    assert [run["status"] for run in result["inferences"]] == ["failed", "queued"]


def test_unknown_context_answers_not_found() -> None:
    with _client() as client:
        response = client.get("/ui-api/v1/contexts/does-not-exist/observability")
    assert response.status_code == 404
