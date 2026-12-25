"""Native Context observability uses the authorized shared computation."""

from collections.abc import Callable, Mapping
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers.context_store import CONTEXT
from helpers.lived_context import open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.observability import StoreBytesView
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.api.http.dashboard.observability import router
from perdura.api.http.deps import get_application_services
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    inference_public_id,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import ContextId, InferenceAddress

pytestmark = pytest.mark.contract_family("public.api")


async def _lived(path: Path) -> list[str]:
    """Two Inferences of four code runs each; the first one failed."""

    context = await open_lived_context(path)
    shown: list[str] = []
    try:
        for index in range(2):
            inference = await context.answers(await context.hears(f"Request {index}"))
            shown.append(str(inference_public_id(inference.origin)))
            for code in range(4):
                await context.ends(
                    await context.runs(f"code-{index}-{code}", inference)
                )
            if index == 0:
                await context.fails(
                    inference,
                    RunFailure(
                        category=ErrorCategory.EXECUTION_FAILED,
                        developer=DeveloperDiagnostic(summary="No answer."),
                        exit_code=1,
                        agent_sentence="The model did not answer.",
                    ),
                )
    finally:
        await context.close()
    return shown


class _Reads:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        if context_id != CONTEXT:
            raise LookupError("Unknown Context")
        return await to_thread.run_sync(
            read_context_rows, self.path, context_id, question
        )

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        del context_id
        empty = StoreBytesView(bytes=0, sampled_at="2026-01-01T00:00:00Z")
        return empty, empty, 1

    async def model_prices(self) -> ModelPrices:
        return ModelPrices()

    async def inference_diagnostics(
        self,
        *,
        context_id: ContextId,
        inference_ids: tuple[InferenceAddress, ...],
        native_inferences: tuple[ContextInferenceOrigin, ...] = (),
    ) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
        del context_id, inference_ids, native_inferences
        return {}


def _client(tmp_path: Path) -> tuple[TestClient, list[str]]:
    path = tmp_path / "domain.db"
    shown = anyio.run(_lived, path)

    class Services:
        diagnostics = DiagnosticsQueries(ObservabilityQueryProvider(_Reads(path)))

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    return TestClient(app, headers={"X-Request-ID": "context-observability"}), shown


def test_route_answers_the_unwrapped_native_owner_view(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    with client:
        response = client.get(f"/ui-api/v1/contexts/{CONTEXT}/observability")
    assert response.status_code == 200, response.text
    assert response.json()["context_id"] == str(CONTEXT)


def test_context_summary_aggregates_all_and_only_its_inferences(tmp_path: Path) -> None:
    client, shown = _client(tmp_path)
    with client:
        response = client.get(f"/ui-api/v1/contexts/{CONTEXT}/observability")
    assert response.status_code == 200
    result = response.json()
    assert (
        result["inference_count"],
        result["code_run_count"],
        result["failed_inference_count"],
    ) == (2, 8, 1)
    assert [run["inference_id"] for run in result["inferences"]] == shown
    # An Inference that nothing has started yet is queued.
    assert [run["status"] for run in result["inferences"]] == ["failed", "queued"]


def test_unknown_context_answers_not_found(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    with client:
        response = client.get("/ui-api/v1/contexts/does-not-exist/observability")
    assert response.status_code == 404
