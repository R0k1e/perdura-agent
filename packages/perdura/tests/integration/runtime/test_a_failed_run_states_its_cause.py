"""A failed inference states its cause to the Dashboard.

A model request the provider refuses fails the inference, and the Dashboard's
inference list carries the derived cause and the provider's status.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.inference_reading import inference_read_facts

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_a_failed_model_request_is_stated_as_the_cause_of_its_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, (400,)):
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Summarise the exports")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    fact.phase is RunPhase.FAILED
                    for fact in inference_read_facts(state)
                ),
                what="the Inference to fail",
            )
            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
            assert listed.status_code == 200, listed.text
            (failed,) = (
                run for run in listed.json()["items"] if run["phase"] == "failed"
            )
            assert failed["failure_cause"] == "model_request_failed"
            assert failed["model_failure"]["status"] == 400
