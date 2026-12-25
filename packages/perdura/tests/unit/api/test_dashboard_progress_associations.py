"""A WorkItem lists each execution it recorded once, and no other item's."""

from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.dashboard_queries import dashboard_queries
from helpers.histories_on_rows import DashboardReads, open_worked_context
from helpers.workspace_folders import workspace_folder_policy
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.api.http.dashboard.contexts import router
from perdura.api.http.deps import get_application_services
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_settings_use_cases import ContextSettingsRuntime
from perdura.app.context_use_cases import ContextUseCases
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.primitive.identities import OccurredAt, WorkItemId


@pytest.mark.anyio
async def test_a_work_item_lists_each_execution_it_recorded_once(
    tmp_path: Path,
) -> None:
    context = await open_worked_context(tmp_path / "work.db")
    inference = await context.answers(await context.hears("job"))
    names = tuple(f"code-{index}" for index in range(4))
    for turn, name in enumerate(names):
        await context.thinks_and_runs(name, inference, UsageMetrics(), turn=turn)
    owner = context.store.context_id
    ran = await context.store.read(lambda rows: rows.all(CODE_RUN_RECORD))
    # The fourth CodeRun served no item, and the first item served no other's.
    served = {"work-0": names[:1], "work-1": names[1:3], "work-2": ()}
    by_run = {run: item for item, runs in served.items() for run in runs}
    await context.store.step(
        lambda tx: tx.put(
            *(
                WorkItemRecord(
                    context_id=owner,
                    work_item_id=WorkItemId(item),
                    goal=f"Inspect {item}",
                )
                for item in served
            ),
            *(
                record.model_copy(
                    update={"work_item_ids": (WorkItemId(by_run[record.code_run_id]),)}
                )
                for record in ran
                if record.code_run_id in by_run
            ),
        )
    )
    queries = dashboard_queries(
        DashboardReads(context.store), clock=lambda: OccurredAt(10_000)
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

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        responses = [
            await client.get(
                f"/ui-api/v1/contexts/{owner}/work-items/{item}",
                headers={"X-Request-ID": f"associations-{item}"},
            )
            for item in served
        ]
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert [
        sorted(run["code_run_id"] for run in response.json()["code_runs"])
        for response in responses
    ] == [list(runs) for runs in served.values()]
    await context.close()
