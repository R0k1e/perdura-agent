"""A Personal Run is never named with the Personal Agent's instructions.

The person's message to the Personal Agent fails on its model request, and
Try again starts a Run with no text of its own. Every surface that lists the
failed work names both Runs after the person's request; the Personal
Context's goal, which instructs its Agent, is not a name.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import ProviderRefusal, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_REFUSED = ProviderRefusal(
    status=400,
    body={"error": {"message": "Request refused.", "type": "invalid_request_error"}},
)
_REQUEST = "整理一下下载文件夹里的发票"


def _failed(state: ContextState, count: int) -> bool:
    """Whether exactly `count` inferences ran and the latest failed."""
    facts = inference_read_facts(state)
    return len(facts) == count and facts[-1].phase is RunPhase.FAILED


async def test_a_retried_personal_run_is_named_after_the_persons_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_REFUSED, _REFUSED)):
        await set_instance_settings(
            store_root, ("--retry", json.dumps({"max_attempts": 1}))
        )
        async with open_lane_host(store_root) as host:
            server = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, _REQUEST)
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda snapshot: _failed(snapshot, 1),
                what="the person's request to fail on its model request",
            )
            state = await host.http.get(f"/ui-api/v1/contexts/{personal_id}/state")
            assert state.status_code == 200, state.text
            retried = await host.http.post(
                f"/ui-api/v1/contexts/{personal_id}:retry",
                json={"expected_revision": state.json()["control_revision"]},
                headers={"Idempotency-Key": "personal-try-again"},
            )
            assert retried.status_code == 200, retried.text
            settled = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda snapshot: _failed(snapshot, 2),
                what="the retried request to fail again",
            )

            attention = await host.http.get("/ui-api/v1/attention")
            assert attention.status_code == 200, attention.text
            failed = [
                run
                for run in attention.json()["failed_inferences"]
                if run["context_id"] == personal_id
            ]
            assert [run["inference_id"] for run in failed] == [
                str(inference_read_facts(settled)[-1].inference_id)
            ]
            assert [(run["name"], run["trigger_excerpt"]) for run in failed] == [
                (_REQUEST, _REQUEST)
            ]

            progress = await host.http.get(
                f"/ui-api/v1/contexts/{personal_id}/progress"
            )
            assert progress.status_code == 200, progress.text
            names = {run["name"] for run in progress.json()["inferences"]}
            assert names == {_REQUEST}
