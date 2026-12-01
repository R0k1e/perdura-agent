"""Context memory HTTP reads use the same real store as Agent recall."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import MemoryActorEvent, MemoryRecord
from perdura.api.http.dashboard.context_memory import router
from perdura.api.http.deps import get_application_services
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.memory_queries import ContextMemoryRead, MemoryQueries
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.no_dashboard_release_input]
ROOT = ContextId("personal")
CHILD = ContextId("research")
WRITER = "context:personal/run:report"


@dataclass
class Reads:
    stores: dict[ContextId, MemoryRuntime]
    denied: frozenset[ContextId] = frozenset()

    async def read(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextMemoryRead:
        LocalOperatorContextReads.authorize_operator_call(call)
        if context_id in self.denied:
            raise ContextAccessDenied("Context memory access is revoked")
        runtime = self.stores.get(context_id)
        return ContextMemoryRead(
            runtime=runtime, memory_root="memory" if runtime else None
        )


def _client(reads: Reads, *, authenticated: bool = True) -> TestClient:
    class Services:
        memory = MemoryQueries(reads)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator" if authenticated else None
        request.state.capabilities = frozenset()
        return await call_next(request)

    return TestClient(app, headers={"X-Request-ID": "context-memory-test"})


@pytest.fixture
async def stores(tmp_path: Path) -> AsyncIterator[Reads]:
    runtimes: dict[ContextId, MemoryRuntime] = {}
    for context_id in (ROOT, CHILD):
        runtime = AuthorizedMemoryStore(
            tmp_path / context_id,
            implementations=builtin_implementations("llm-wiki"),
            context_id=context_id,
        )
        await runtime.initialize()
        await runtime.upsert(
            MemoryRecord(
                path="preferences/report-format.md",
                type="insight",
                title="Report format",
                content=f"Report format owned by {context_id}.",
                description="Use when producing reports",
                generated=MemoryActorEvent(
                    by=WRITER if context_id == ROOT else "context:research/run:local",
                    at="2026-09-30T08:00:00Z",
                ),
            )
        )
        runtimes[context_id] = runtime
    try:
        yield Reads(runtimes)
    finally:
        for runtime in runtimes.values():
            await runtime.shutdown()


@pytest.mark.parametrize("owner", (ROOT, CHILD))
async def test_listing_is_the_selected_store_index_the_agent_sees(
    stores: Reads, owner: ContextId
) -> None:
    expected = (await stores.stores[owner].build_context_snapshot()).prompt_text
    with _client(stores) as client:
        response = client.get(f"/ui-api/v1/contexts/{owner}/memory")
    assert response.status_code == 200
    result = response.json()
    assert (result["context_id"], result["available"], result["memory_root"]) == (
        owner,
        True,
        "memory",
    )
    assert result["section"]["kind"] == "memory_index"
    assert result["section"]["body"] == expected
    assert expected


@pytest.mark.parametrize("owner", (ROOT, CHILD))
async def test_typed_get_preserves_the_selected_context_and_recorded_writer(
    stores: Reads, owner: ContextId
) -> None:
    with _client(stores) as client:
        response = client.get(
            f"/ui-api/v1/contexts/{owner}/memory/concepts/preferences/report-format.md"
        )
    assert response.status_code == 200
    result = response.json()
    record = await stores.stores[owner].get("preferences/report-format.md")
    assert (result["context_id"], result["path"], result["content"]) == (
        owner,
        record.path,
        record.content,
    )
    assert record.generated is not None
    assert result["generated_by"] == record.generated.by
    assert result["generated_at"] == "2026-09-30T08:00:00Z"


async def test_absent_concept_is_not_found(stores: Reads) -> None:
    with _client(stores) as client:
        response = client.get(
            f"/ui-api/v1/contexts/{ROOT}/memory/concepts/preferences/absent.md"
        )
    assert response.status_code == 404


async def test_unavailable_provider_is_distinct_from_an_empty_store() -> None:
    with _client(Reads({})) as client:
        response = client.get(f"/ui-api/v1/contexts/{ROOT}/memory")
        concept = client.get(f"/ui-api/v1/contexts/{ROOT}/memory/concepts/absent.md")
    assert response.status_code == 200
    assert response.json() == {
        "context_id": ROOT,
        "available": False,
        "memory_root": None,
        "section": None,
    }
    assert concept.status_code == 404


async def test_empty_available_store_retains_its_root(tmp_path: Path) -> None:
    runtime = AuthorizedMemoryStore(
        tmp_path, implementations=builtin_implementations("llm-wiki"), context_id=ROOT
    )
    await runtime.initialize()
    try:
        with _client(Reads({ROOT: runtime})) as client:
            response = client.get(f"/ui-api/v1/contexts/{ROOT}/memory")
        assert response.status_code == 200
        result = response.json()
        assert (result["available"], result["memory_root"]) == (True, "memory")
        assert result["section"] is None
    finally:
        await runtime.shutdown()


@pytest.mark.parametrize("suffix", ("", "/concepts/preferences/report-format.md"))
async def test_revoked_context_refuses_memory_reads(stores: Reads, suffix: str) -> None:
    with _client(Reads(stores.stores, frozenset({ROOT}))) as client:
        response = client.get(f"/ui-api/v1/contexts/{ROOT}/memory{suffix}")
    assert response.status_code == 403


async def test_memory_read_requires_the_authenticated_operator(stores: Reads) -> None:
    with _client(stores, authenticated=False) as client:
        response = client.get(f"/ui-api/v1/contexts/{ROOT}/memory")
    assert response.status_code == 403
