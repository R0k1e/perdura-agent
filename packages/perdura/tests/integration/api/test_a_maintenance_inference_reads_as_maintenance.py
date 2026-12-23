"""An Inference that maintained the context reads as Maintenance on the Dashboard.

A real Host runs Personal with scripted model turns: its code asks for
Maintenance, the Maintenance inference answers, and the Dashboard activity
states what started each Inference.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.kernel.context.code_run_state import InferencePhase

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.mark.anyio
async def test_a_maintenance_inference_is_labelled_as_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn("Tidy up.", "await me.maintain('the tail is long')"),
        "Asked for Maintenance.",
        "Maintained.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Keep it short")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    admission.maintenance
                    and admission.lifecycle is not None
                    and admission.lifecycle.phase is InferencePhase.SUCCEEDED
                    for admission in state.code_runs.admissions
                ),
                what="the Maintenance inference to end",
            )
            page = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/activity",
                params={"filter": "all"},
            )
            inferences = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/inferences"
            )

    assert page.status_code == 200, page.text
    triggers = [
        item["trigger"]
        for item in page.json()["items"]
        if item["kind"] == "inference_returned"
    ]
    assert sorted(triggers) == ["maintenance", "message"]
    assert inferences.status_code == 200, inferences.text
    marked = [item.get("maintenance") is True for item in inferences.json()["items"]]
    assert sorted(marked) == [False, True]


__all__: list[str] = []
