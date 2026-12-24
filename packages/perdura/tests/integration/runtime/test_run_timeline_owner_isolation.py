"""Concurrent native Runs keep Dashboard timelines on exact owners."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextLifecycle,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("public.api"),
]

_OBSERVE = code_tool_turn("Record one observation.", "observation = 'observed'")
_PARK = code_tool_turn("Read the observation.", "observation")
_IDLE = "Ready for another request."


async def test_concurrent_run_timelines_keep_their_exact_context_run_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path, monkeypatch, (_OBSERVE, _PARK, _IDLE, _OBSERVE, _PARK, _IDLE)
    ):
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            started_runs: list[ContextCreated] = []
            try:
                for task, key in (
                    ("first concurrent Context Run", "run:timeline-first"),
                    ("second concurrent Context Run", "run:timeline-second"),
                ):
                    started_result = await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions=task,
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                            ),
                        ),
                        idempotency_key=IdempotencyKey(key),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    started_runs.append(started)
                    execution_state = await host.on_loop(
                        wait_for_context_state,
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: bool(snapshot.inferences)
                        and snapshot.active_inference is None,
                        what="the Context inference to conclude",
                    )
                    (admission,) = execution_state.inferences
                    assert admission.lifecycle is not None
                    assert admission.lifecycle.phase is InferencePhase.SUCCEEDED, (
                        admission.lifecycle
                    )

                assert len({run.context_id for run in started_runs}) == 2
                execution_ids = {
                    started.context_id: (
                        await view_context(
                            state.services.runtime, ContextId(started.context_id)
                        )
                    )
                    .inferences[-1]
                    .origin.operation_id
                    for started in started_runs
                }
                assert len(set(execution_ids.values())) == 2

                timelines: list[tuple[str, set[str]]] = []

                async def read_timeline(started: ContextCreated) -> None:
                    context_id = ContextId(started.context_id)
                    run_id = execution_ids[started.context_id]
                    headers = {"X-Request-ID": f"timeline-{run_id}"}
                    detail = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/inferences/{run_id}",
                        headers=headers,
                    )
                    assert detail.status_code == 200, detail.text
                    detail_body = detail.json()
                    assert detail_body["inference"]["inference_id"] == str(run_id)
                    assert detail_body["code_run_count"] > 0

                    timeline = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/code-runs?inference_id={run_id}",
                        headers=headers,
                    )
                    assert timeline.status_code == 200, timeline.text
                    steps = timeline.json()["items"]
                    assert steps
                    assert all(
                        step["context_id"] == str(context_id)
                        and step["inference_id"] == str(run_id)
                        for step in steps
                    )
                    timelines.append(
                        (str(run_id), {step["code_run_id"] for step in steps})
                    )

                async with anyio.create_task_group() as group:
                    for started in started_runs:
                        group.start_soon(read_timeline, started)

                assert {run_id for run_id, _step_ids in timelines} == {
                    str(execution_ids[run.context_id]) for run in started_runs
                }
                assert all(step_ids for _run_id, step_ids in timelines)
                assert timelines[0][1].isdisjoint(timelines[1][1])
            finally:
                for started in started_runs:
                    lifecycle = await host.sdk.workspaces.lifecycle(
                        SdkContextId(started.context_id)
                    )
                    assert isinstance(lifecycle, Success), lifecycle
                    closed = await host.sdk.workspaces.archive(
                        SdkContextId(started.context_id),
                        PublicWorkspaceArchiveRequest(
                            expected_revision=lifecycle.unwrap().revision
                        ),
                        wait_for_archived=True,
                        idempotency_key=IdempotencyKey(f"close:{started.context_id}"),
                    )
                    assert isinstance(closed, Success), closed
                    assert closed.unwrap().lifecycle is ContextLifecycle.CLOSED
