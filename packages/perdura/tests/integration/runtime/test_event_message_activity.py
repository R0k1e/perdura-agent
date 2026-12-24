"""A recorded message-action fire does not claim an effect or a Run outcome."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import SubscriptionId
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.events"),
    pytest.mark.no_dashboard_release_input,
]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed script registers a workspace file-watch subscription and returns without process or package operations.",
)
@pytest.mark.anyio
async def test_a_message_fire_reports_its_owner_without_an_operation_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "event-message-activity"
    turn = execute_python_turn(
        "Subscribe to the Context workspace for a later input.",
        "subscription = await events.subscribe(\n"
        '    source=events.source.file.watch(["signal.txt"], changes=["created"]),\n'
        ")\n" + return_expression(),
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            owner = await permitted_workspace_context(host)
            await converse(host, owner, "Watch for a later signal")
            finished = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].settled_at is not None,
                what="the subscribing execution to settle",
            )
            assert inference_read_facts(finished)[-1].phase is RunPhase.SUCCEEDED
            listed = await host.http.get(f"/api/v1/contexts/{owner}/events")
            assert listed.status_code == 200, listed.text
            (subscription,) = [
                event for event in listed.json() if event["origin"] == "agent"
            ]
            state = await host.http.get(f"/api/v1/contexts/{owner}/state")
            paused = await host.http.post(
                f"/api/v1/contexts/{owner}:pause",
                json={"expected_revision": state.json()["control_revision"]},
                headers=headers("event-activity-pause", "event-activity-pause"),
            )
            assert paused.status_code == 200, paused.text
            signal = context_workspace_root(root, ContextId(owner)) / "signal.txt"
            signal.write_text("a new input\n", encoding="utf-8")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda snapshot: snapshot.events.require(
                    SubscriptionId(subscription["event_id"])
                ).fire_count
                == 1,
                what="the paused Context's file subscription to fire",
            )

            response = await host.http.get(
                f"/api/v1/contexts/{owner}/events/activity",
                params={"event_id": subscription["event_id"]},
            )

            assert response.status_code == 200, response.text
            (activity,) = response.json()
            assert activity["event_id"] == subscription["event_id"]
            assert activity["occurrence"]["path"] == "signal.txt"
            assert activity["execution"] == {
                "kind": "wake",
                "owner_context_id": owner,
            }
            assert activity["outcome"] is None
