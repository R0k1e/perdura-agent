"""A text-only native inference leaves an idle workspace on Dashboard reads."""

from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.anyio


async def _states(host: LaneHost, context_id: str) -> tuple[bool, bool]:
    progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
    directory = await host.http.get("/ui-api/v1/workspaces")
    assert progress.status_code == 200, progress.text
    assert directory.status_code == 200, directory.text
    (listed,) = (
        item for item in directory.json()["items"] if item["context_id"] == context_id
    )
    return progress.json()["waits_only_for_reply"], listed["waits_only_for_reply"]


async def _settles_to(
    host: LaneHost, context_id: str, expected: tuple[bool, bool]
) -> None:
    observed = await _states(host, context_id)
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while observed != expected:
            await anyio.sleep(0.2)
            observed = await _states(host, context_id)
    assert observed == expected


async def test_a_text_only_inference_reads_idle_after_it_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        ("The answer is ready.",),
    ):
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Answer once",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("a-finished-text-answer"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.inferences)
                and state.inferences[-1].lifecycle.phase is InferencePhase.SUCCEEDED,
                what="the text-only inference to finish",
            )
            await _settles_to(host, context_id, (False, False))
            progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
            assert progress.status_code == 200, progress.text
            assert [item["phase"] for item in progress.json()["inferences"]] == [
                "succeeded"
            ]


async def test_a_finished_inference_awaiting_nothing_reads_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    answer = "Ready for the next message."
    async with scripted_inference(root, monkeypatch, (answer,)) as inference:
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Answer and wait",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("a-finished-inference-awaiting-nothing"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    note.text == answer for note in state.notes
                ),
                what="the inference to finish without submitting work",
            )
            progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
            directory = await host.http.get("/ui-api/v1/workspaces")
            assert progress.status_code == 200, progress.text
            assert directory.status_code == 200, directory.text
            (listed,) = (
                item
                for item in directory.json()["items"]
                if item["context_id"] == context_id
            )
            detailed = progress.json()
            # A completed native inference reads idle on both surfaces.
            # It needs no special waits_only_for_reply flag.
            assert [item["phase"] for item in detailed["inferences"]] == ["succeeded"]
            assert listed["latest_inference"]["phase"] == "succeeded"
            (watch,) = state.subscriptions
            assert watch.subscription.origin.value == "runtime"
            assert not watch.cancelled
            assert detailed["continuation_conditions"] == []
            assert detailed["pending_requests"] == []
            assert detailed["work_items"] == []
            assert detailed["attention_inference_id"] is None
            assert detailed["code_execution"] is None
            assert listed["pending_request_count"] == 0
            assert listed["failed_inference_count"] == 0
            assert listed["code_execution"] is None
            assert inference.request_count == 1
