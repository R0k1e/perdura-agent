"""Concurrent native Runs keep Dashboard timelines on exact owners."""

from __future__ import annotations

import anyio
import pytest
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from perdura.abi.execution.run_phase import RunPhase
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
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("public.api"),
]

_PARK_RUN = execute_python_turn(
    "Record one Step and keep this Run available for observation.",
    "await suspend()",
)


async def test_concurrent_run_timelines_keep_their_exact_context_run_owner(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(
        (OBSERVE_INPUT_PROGRAM, _PARK_RUN, OBSERVE_INPUT_PROGRAM, _PARK_RUN)
    )
    state = host_server_state(host.app)
    started_runs: list[ContextCreated] = []
    try:
        for task, key in (
            ("first concurrent Context Run", "run:timeline-first"),
            ("second concurrent Context Run", "run:timeline-second"),
        ):
            started_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal=task,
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
                predicate=lambda snapshot: bool(snapshot.runs)
                and (
                    snapshot.runs[-1].phase is RunPhase.WAITING
                    or snapshot.runs[-1].phase
                    in {RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.SUCCEEDED}
                    or snapshot.record.goal_outcome is not None
                ),
                what="Context execution to reach WAITING",
            )
            assert execution_state.runs[-1].phase is RunPhase.WAITING, (
                execution_state.runs[-1]
            )

        assert len({run.context_id for run in started_runs}) == 2
        execution_ids = {
            started.context_id: state.services.runtime.resident_state(
                ContextId(started.context_id)
            )
            .runs[-1]
            .invocation.run_id
            for started in started_runs
        }
        assert len(set(execution_ids.values())) == 2

        timelines: list[tuple[str, set[str]]] = []

        async def read_timeline(started: ContextCreated) -> None:
            context_id = ContextId(started.context_id)
            run_id = execution_ids[started.context_id]
            headers = {"X-Request-ID": f"timeline-{run_id}"}
            detail = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/runs/{run_id}",
                headers=headers,
            )
            assert detail.status_code == 200, detail.text
            detail_body = detail.json()
            assert detail_body["context_id"] == str(context_id)
            assert detail_body["run_id"] == str(run_id)
            assert detail_body["steps"]
            assert all(
                step["context_id"] == str(context_id) and step["run_id"] == str(run_id)
                for step in detail_body["steps"]
            )

            timeline = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/runs/{run_id}/steps",
                headers=headers,
            )
            assert timeline.status_code == 200, timeline.text
            steps = timeline.json()["items"]
            assert steps
            assert all(
                step["context_id"] == str(context_id) and step["run_id"] == str(run_id)
                for step in steps
            )
            timelines.append((str(run_id), {step["step_id"] for step in steps}))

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
