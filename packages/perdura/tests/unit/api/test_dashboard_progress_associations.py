"""Progress associates a snapshot's Steps once across its WorkItems."""

from pathlib import Path
from unittest.mock import MagicMock

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers.long_context_history import LongContext, long_context
from helpers.long_context_reads import LongContextStepReads
from helpers.workspace_folders import workspace_folder_policy
from perdura.api.http.dashboard.contexts import router
from perdura.api.http.deps import get_application_services
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_settings_use_cases import ContextSettingsRuntime
from perdura.app.context_use_cases import ContextUseCases
from perdura.kernel.context.work.records import WorkItemRecord, WorkState
from perdura.primitive.identities import OccurredAt, WorkItemId


def test_progress_associates_each_step_once():
    fixture = long_context(runs=1, steps_per_run=4, messages_per_run=1)
    owner = fixture.state.record.context_id
    items = tuple(
        WorkItemRecord(
            context_id=owner,
            work_item_id=WorkItemId(f"work-{index}"),
            goal=f"Inspect part {index}",
            activity_step_ids=(fixture.state.steps[index].step_id,),
        )
        for index in range(3)
    )
    state = fixture.state.model_copy(update={"work": WorkState(items=items)})

    class Reads(LongContextStepReads):
        async def pending_requests(self, call, state):
            return ()

    reads = Reads(LongContext(state, fixture.log))
    queries = ContextDashboardQueries(
        reads,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(reads, clock=lambda: OccurredAt(10)),
    )

    class Services:
        contexts = ContextUseCases(
            queries,
            runtime=MagicMock(spec=ContextSettingsRuntime),
            provisioning=MagicMock(spec=ContextProvisioningService),
            folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
        )

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    with TestClient(app) as client:
        response = client.get(
            f"/ui-api/v1/contexts/{owner}/progress",
            headers={"X-Request-ID": "progress-associations"},
        )
    assert response.status_code == 200, response.text
    assert [
        [step["step_id"] for step in item["steps"]]
        for item in response.json()["work_items"]
    ] == [[str(step_id) for step_id in item.activity_step_ids] for item in items]
