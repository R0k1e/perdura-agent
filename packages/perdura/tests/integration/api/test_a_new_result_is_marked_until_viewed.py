"""A result the person has not viewed is marked unseen until they view that version."""

from __future__ import annotations

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from perdura.abi.context import ContextLifecycle
from perdura.contracts.dashboard.contexts import (
    DashboardAttentionView,
    DashboardContextResultView,
    DashboardSeenView,
)
from perdura.contracts.dashboard.result_page import DashboardResultPage
from perdura.contracts.dashboard.workspace_lifecycle import (
    DashboardWorkspaceLifecycleView,
)
from perdura.primitive.dashboard_seen import DashboardSeenKind
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.messaging"),
]

_SUBMIT_RUN = execute_python_turn(
    "Submit one report.",
    'tracked = await work.create(goal="Review evidence", refs=[opening_request], '
    'done_when=["The review report is ready."])\n'
    "await tracked.start()\n"
    '(me.agentdir / "report.md").write_text("Reviewed evidence")\n'
    'await tracked.complete(title="Review report", '
    'files=[str(me.agentdir / "report.md")])\n' + return_expression("True"),
    opening_reference=True,
)


async def _submissions(
    host: LaneHost, context_id: ContextId
) -> list[DashboardContextResultView]:
    response = await host.http.get("/ui-api/v1/attention")
    assert response.status_code == 200, response.text
    view = DashboardAttentionView.model_validate(response.json())
    return [item for item in view.submissions if item.context_id == context_id]


async def _mark(
    host: LaneHost,
    context_id: ContextId,
    submission: DashboardContextResultView,
    *,
    version: int,
    key: str,
) -> DashboardSeenView:
    response = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}/seen",
        json={
            "kind": DashboardSeenKind.RESULT.value,
            "subject": str(submission.series_id or submission.work_item_id),
            "version": version,
        },
        headers={"Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text
    return DashboardSeenView.model_validate(response.json())


async def _completed_workspace(host: LaneHost, key: str, goal: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=goal,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    completed = await wait_for_store_completion(
        host.store_root, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return str(completed.unwrap().context_id)


async def _listed(host: LaneHost, workspace_id: str, **params: object) -> list[str]:
    response = await host.http.get(
        "/ui-api/v1/results", params={"limit": 100, **params}
    )
    assert response.status_code == 200, response.text
    page = DashboardResultPage.model_validate(response.json())
    return [item.title for item in page.items if str(item.context_id) == workspace_id]


async def _closed(host: LaneHost, workspace_id: str) -> DashboardWorkspaceLifecycleView:
    await host.on_loop(
        wait_for_context_state,
        host_server_state(host.app),
        context_id=workspace_id,
        predicate=lambda state: state.record.lifecycle is ContextLifecycle.CLOSED,
        what="the workspace closed",
    )
    response = await host.http.get(f"/ui-api/v1/workspaces/{workspace_id}/lifecycle")
    assert response.status_code == 200, response.text
    return DashboardWorkspaceLifecycleView.model_validate(response.json())


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script submits a fixed WorkItem result and reads its version; it launches no process or dependency installation.",
)
async def test_a_result_is_unseen_until_its_version_is_viewed(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_SUBMIT_RUN,))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Review the evidence.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("new-result-is-marked-run"),
    )
    assert isinstance(created, Success), created
    completed = await wait_for_store_completion(
        host.store_root, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    context_id = ContextId(completed.unwrap().context_id)

    (submission,) = await _submissions(host, context_id)
    assert submission.unseen

    recorded = await _mark(
        host, context_id, submission, version=submission.version, key="seen-head"
    )
    assert recorded.seen_version == submission.version
    (viewed,) = await _submissions(host, context_id)
    assert not viewed.unseen

    listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/results")
    assert listed.status_code == 200, listed.text
    assert [item["unseen"] for item in listed.json()["items"]] == [False]

    # Viewing an older version does not hide a newer one.
    older = await _mark(
        host,
        context_id,
        submission,
        version=max(submission.version - 1, 0),
        key="seen-older",
    )
    assert older.seen_version == submission.version

    unknown = await host.http.post(
        "/ui-api/v1/contexts/not-a-context/seen",
        json={"kind": "result", "subject": "x", "version": 1},
        headers={"Idempotency-Key": "seen-unknown"},
    )
    assert unknown.status_code == 404, unknown.text


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script submits fixed WorkItem results for paging, search and archive reads; it launches no process or dependency installation.",
)
async def test_the_results_read_pages_searches_and_hides_archived_workspaces(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_SUBMIT_RUN,))
    context_id = await _completed_workspace(
        host, "results-page-run", "Review the evidence for the results page."
    )

    # Perdura may already have reclaimed the returned workspace; the default
    # read lists its result either way.
    page = DashboardResultPage.model_validate(
        (await host.http.get("/ui-api/v1/results", params={"limit": 100})).json()
    )
    mine = [item for item in page.items if str(item.context_id) == context_id]
    assert [item.title for item in mine] == ["Review report"]
    assert page.total_count >= 1
    stamps = [float(item.committed_at) for item in page.items]
    assert stamps == sorted(stamps, reverse=True)

    found = await host.http.get(
        "/ui-api/v1/results", params={"q": "review report", "context_id": context_id}
    )
    assert found.status_code == 200, found.text
    assert [item["title"] for item in found.json()["items"]] == ["Review report"]
    missed = await host.http.get(
        "/ui-api/v1/results", params={"q": "no such result", "context_id": context_id}
    )
    assert missed.json()["items"] == []

    one = await host.http.get(
        "/ui-api/v1/results", params={"limit": 1, "context_id": context_id}
    )
    assert one.json()["next_cursor"] is None
    refused = await host.http.get("/ui-api/v1/results", params={"cursor": "nope"})
    assert refused.status_code == 400, refused.text


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script submits a fixed WorkItem result and reads or archives its workspace; it launches no process or dependency installation.",
)
async def test_a_reclaimed_workspace_stays_listed_until_a_person_archives_it(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_SUBMIT_RUN,))
    workspace_id = await _completed_workspace(
        host, "reclaimed-results-run", "Review the evidence, then let it rest."
    )

    if native_execution():
        # A continuing workspace stays open after its last WorkItem settles.
        response = await host.http.get(
            f"/ui-api/v1/workspaces/{workspace_id}/lifecycle"
        )
        assert response.status_code == 200, response.text
        lifecycle = DashboardWorkspaceLifecycleView.model_validate(response.json())
        assert lifecycle.lifecycle is ContextLifecycle.OPEN
    else:
        lifecycle = await _closed(host, workspace_id)
        assert lifecycle.lifecycle is ContextLifecycle.CLOSED
    detail = await host.http.get(f"/ui-api/v1/contexts/{workspace_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["reopens_on_message"] is (not native_execution()), detail.text
    assert await _listed(host, workspace_id) == ["Review report"]

    archived = await host.http.post(
        f"/ui-api/v1/workspaces/{workspace_id}:archive",
        params={"wait_for_archived": "true"},
        json={"expected_revision": lifecycle.revision},
        headers={"Idempotency-Key": "archive-reclaimed-results"},
    )
    assert archived.status_code == 200, archived.text
    detail = await host.http.get(f"/ui-api/v1/contexts/{workspace_id}")
    assert detail.json()["reopens_on_message"] is False, detail.text
    assert await _listed(host, workspace_id) == []
    assert await _listed(host, workspace_id, include_archived=True) == ["Review report"]
    # A read filtered to the workspace still lists it.
    own = await _listed(host, workspace_id, context_id=workspace_id)
    assert own == ["Review report"]
