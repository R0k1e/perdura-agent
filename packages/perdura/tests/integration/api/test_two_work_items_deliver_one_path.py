"""Two WorkItems that deliver a file at the same path share one version series."""

from __future__ import annotations

import pytest
from helpers.context_completion import wait_for_store_completion
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from perdura.contracts.dashboard.contexts import (
    DashboardContextProgressView,
    DashboardContextResultDetailView,
    DashboardContextResultListView,
)
from perdura.primitive.idempotency import IdempotencyKey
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

_DELIVER_TWICE = execute_python_turn(
    "Deliver one path from two WorkItems.",
    'first = await work.create(goal="Draft the report", refs=[opening_request], '
    'done_when=["A draft is ready."])\n'
    'second = await work.create(goal="Revise the report", refs=[opening_request], '
    'done_when=["A revision is ready."])\n'
    "await first.start()\n"
    "await second.start()\n"
    'report = me.agentdir / "report.md"\n'
    'report.write_text("Draft")\n'
    'await first.complete(title="Draft", files=[str(report)])\n'
    'report.write_text("Revision")\n'
    'await second.complete(title="Revision", files=[str(report)])\n'
    "await second.start()\n"
    'await second.complete(title="Revision again", files=[str(report)])\n'
    + return_expression("True"),
    opening_reference=True,
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script completes two WorkItems with a file; it launches no process or dependency installation.",
)
async def test_the_second_delivery_versions_the_path_and_same_bytes_do_not(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_DELIVER_TWICE,))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Write the report.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("two-work-items-one-path"),
    )
    assert isinstance(created, Success), created
    completed = await wait_for_store_completion(
        host.store_root, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    base = f"/ui-api/v1/contexts/{completed.unwrap().context_id}"

    listed = DashboardContextResultListView.model_validate(
        (await host.http.get(f"{base}/results")).json()
    )
    (head,) = [item for item in listed.items if item.series_id is not None]
    assert head.version == 2

    detail = DashboardContextResultDetailView.model_validate(
        (await host.http.get(f"{base}/results/{head.result_id}")).json()
    )
    assert [item.version for item in detail.versions] == [1, 2]
    first, second = (item.work_item_id for item in detail.versions)

    progress = DashboardContextProgressView.model_validate(
        (await host.http.get(f"{base}/progress")).json()
    )
    versions = {item.work_item_id: item.result_version for item in progress.work_items}
    assert versions == {first: 1, second: 2}
