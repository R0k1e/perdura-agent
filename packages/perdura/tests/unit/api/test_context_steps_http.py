"""Native Step routes preserve recorded evidence and exact owner selection."""

from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers import http_app
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.long_context_reads import LongContextStepReads
from perdura.api.http.dashboard.context_steps import router
from perdura.api.http.deps import get_application_services
from perdura.app.application_boundary import BoundaryCallContext, BoundarySourcePlane
from perdura.app.context_step_queries import ContextStepQueries
from perdura.primitive.identities import ContextId, RequestId, RunId


class Reads(LongContextStepReads):
    async def snapshot(self, call: BoundaryCallContext, context_id: ContextId):
        assert call.source_plane is BoundarySourcePlane.DASHBOARD
        assert call.principal_id == "local:operator"
        assert call.request_id == RequestId("native-step-http")
        return await super().snapshot(call, context_id)


def _client(*, unavailable_wakes: bool = False, steps_per_run: int = 12) -> TestClient:
    fixture = long_context(
        runs=2,
        steps_per_run=steps_per_run,
        messages_per_run=13,
    )
    if not unavailable_wakes:
        fixture = type(fixture)(
            fixture.state.model_copy(
                update={
                    "steps": tuple(
                        step.model_copy(
                            update={
                                "wake_message_ids": tuple(
                                    identity
                                    for identity in step.wake_message_ids
                                    if identity in fixture.log
                                )
                            }
                        )
                        for step in fixture.state.steps
                    )
                }
            ),
            fixture.log,
        )
    reads = Reads(fixture)

    class Services:
        steps = ContextStepQueries(reads)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        request.state.request_id = "native-step-http"
        return await call_next(request)

    return TestClient(app)


@pytest.mark.anyio
@pytest.mark.parametrize("steps_per_run", (12, 101))
async def test_run_step_reader_consumes_actual_http_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps_per_run: int
) -> None:
    with _client(steps_per_run=steps_per_run) as client:

        async def read_response(store_root: Path, *, path: str) -> bytes:
            assert store_root == tmp_path
            response = client.get(path)
            response.raise_for_status()
            return response.content

        monkeypatch.setattr(http_app, "_read_test_dashboard_response", read_response)
        steps = await http_app.read_test_run_steps(
            tmp_path, LONG_CONTEXT_ID, RunId("run-1")
        )

    assert [step.step_id for step in steps] == [
        f"run-1:step-{index}" for index in range(steps_per_run)
    ]


@pytest.mark.parametrize(
    "suffix",
    (
        "",
        "/run-1:step-3",
        "/run-1:step-3/detail",
        "/run-1:step-3/full-context",
        "/run-1:step-3/file-changes",
    ),
)
def test_native_step_routes_project_the_exact_owner(suffix: str) -> None:
    with _client() as client:
        response = client.get(
            f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-1/steps{suffix}"
        )
    assert response.status_code == 200, response.text
    result = response.json()
    if suffix in ("", "/run-1:step-3/full-context", "/run-1:step-3/file-changes"):
        assert result["context_id"] == str(LONG_CONTEXT_ID)
        assert result["run_id"] == "run-1"
    if suffix == "/run-1:step-3/full-context":
        assert result["availability"] == "available"
        assert result["full_context"]
        assert result["live_variables"] is not None
    if suffix == "/run-1:step-3/detail":
        assert result["canonical_code"]


def test_native_step_pages_are_ordered_non_overlapping_and_resumable() -> None:
    path = f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-1/steps"
    with _client() as client:
        first = client.get(path, params={"limit": 5})
        assert first.status_code == 200
        cursor = first.json()["next_after"]
        second = client.get(path, params={"limit": 5, "after": cursor})
        assert second.status_code == 200
        repeated = client.get(path, params={"limit": 5})
        assert repeated.status_code == 200
    first_ids = [item["step_id"] for item in first.json()["items"]]
    second_ids = [item["step_id"] for item in second.json()["items"]]
    assert first_ids == [f"run-1:step-{index}" for index in range(5)]
    assert second_ids == [f"run-1:step-{index}" for index in range(5, 10)]
    assert set(first_ids).isdisjoint(second_ids)
    assert repeated.json() == first.json()
    # run-1 continues the conversation run-0 began, so its Steps are numbered
    # after run-0's.
    offset = first.json()["items"][0]["step_seq"]
    for page in (first.json(), second.json()):
        assert (page["context_id"], page["run_id"]) == (
            str(LONG_CONTEXT_ID),
            "run-1",
        )
        for item in page["items"]:
            index = item["step_seq"] - offset
            assert (item["context_id"], item["run_id"], item["step_id"]) == (
                str(LONG_CONTEXT_ID),
                "run-1",
                f"run-1:step-{index}",
            )
            assert item["admitted_at"] == 100.0 * (index + 1) + 1
            assert item["settled_at"] == item["admitted_at"] + 50.0


@pytest.mark.parametrize(
    "suffix",
    (
        "/run-0:step-3",
        "/run-0:step-3/detail",
        "/run-0:step-3/full-context",
        "/run-0:step-3/file-changes",
        "?after=run-0:step-3",
    ),
)
def test_a_step_or_cursor_from_another_run_is_refused(suffix: str) -> None:
    with _client() as client:
        response = client.get(
            f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-1/steps{suffix}"
        )
    assert response.status_code == 404
    assert response.json()["detail"]


@pytest.mark.parametrize("limit", (0, 501))
def test_step_page_limit_is_validated_at_the_http_boundary(limit: int) -> None:
    with _client() as client:
        response = client.get(
            f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-1/steps",
            params={"limit": limit},
        )
    assert response.status_code == 422


def test_unavailable_recorded_wake_is_an_explicit_http_failure() -> None:
    with _client(unavailable_wakes=True) as client:
        response = client.get(f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-1/steps")
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "validation"


@pytest.mark.parametrize(
    ("run_id", "suffix", "missing_identity"),
    (
        ("missing-run", "", "missing-run"),
        ("run-1", "/missing-step", "missing-step"),
        ("run-1", "/run-0:step-3/detail", "run-0:step-3"),
        ("run-1", "?after=missing-cursor", "missing-cursor"),
    ),
)
def test_absent_or_foreign_history_names_the_requested_identity_in_not_found(
    run_id: str, suffix: str, missing_identity: str
) -> None:
    with _client() as client:
        response = client.get(
            f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/{run_id}/steps{suffix}"
        )
    assert response.status_code == 404, response.text
    problem = response.json()["detail"]
    assert problem["code"] == "not_found"
    assert problem["request_id"] == "native-step-http"
    assert missing_identity in problem["message"]
