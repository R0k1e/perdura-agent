"""Public and Dashboard controls protect Context revisions and current work."""

import threading
from collections import deque
from pathlib import Path

import anyio
import pytest
from fastapi import FastAPI
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from httpx import ASGITransport
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase, StepOperationOrigin
from perdura.api.http.deps import (
    SERVER_STATE_KEY,
    HostServerState,
)
from perdura.kernel.context.control import CONTEXT_CONTROLLED
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    RunId,
)
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
)
from perdura.sdk import (
    ContextId as PublicContextId,
)
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]


class _HoldingFirstInference(QueuedInferenceServer):
    """Hold the first real Host inference operation until pause is committed."""

    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self._responses = deque(responses)
        self.first_request_started = threading.Event()
        self.release_first_request = threading.Event()
        self._turn_lock = threading.Lock()
        self._turns = 0

    def _select_response(self) -> ScriptedTurn:
        with self._turn_lock:
            self._turns += 1
            first_turn = self._turns == 1
        if first_turn:
            self.first_request_started.set()
            if not self.release_first_request.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("The pause test did not release its first inference")
        return self._responses.popleft()

    def __exit__(self, *exc: object) -> None:
        self.release_first_request.set()
        super().__exit__(*exc)


async def _wait_for_host_run_phase(
    runtime, context_id: ContextId, run_id: RunId, phase: RunPhase
):
    subscription = runtime.subscribe(context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                state = await runtime.snapshot(context_id)
                if state.run(run_id).phase is phase:
                    return state
                await subscription.receive()
    finally:
        await subscription.aclose()


def _host_server_state(app: FastAPI) -> HostServerState:
    state = getattr(app.state, SERVER_STATE_KEY, None)
    assert isinstance(state, HostServerState)
    return state


@pytest.mark.anyio
async def test_public_and_dashboard_context_controls_keep_revision_and_retry_authority(
    tmp_path: Path,
) -> None:
    async with open_lane_host(tmp_path / "instance") as host:
        context_id = await personal_context_id(host)
        revision = 0
        for plane in ("api", "ui-api"):
            pause_path = f"/{plane}/v1/contexts/{context_id}:pause"
            body = {"expected_revision": revision}
            headers = {
                "Idempotency-Key": f"{plane}-pause",
                "X-Request-ID": f"{plane}-pause",
            }
            paused = await host.http.post(pause_path, json=body, headers=headers)
            assert paused.status_code == 200, paused.text
            assert paused.json()["status"] == "paused"
            assert paused.json()["control_revision"] == revision + 1
            retried = await host.http.post(pause_path, json=body, headers=headers)
            assert retried.status_code == 200, retried.text
            assert retried.json() == paused.json()
            stale = await host.http.post(
                pause_path, json=body, headers={"Idempotency-Key": f"{plane}-stale"}
            )
            assert stale.status_code == 409, stale.text
            revision += 1
            resumed = await host.http.post(
                f"/{plane}/v1/contexts/{context_id}:resume",
                json={"expected_revision": revision},
                headers={"Idempotency-Key": f"{plane}-resume"},
            )
            assert resumed.status_code == 200, resumed.text
            revision += 1
            assert resumed.json()["control_revision"] == revision
        invalid_resume = await host.http.post(
            f"/api/v1/contexts/{context_id}:resume",
            json={"expected_revision": revision},
            headers={"Idempotency-Key": "not-paused-resume"},
        )
        assert invalid_resume.status_code == 409, invalid_resume.text
        runtime = _host_server_state(host.app).services.runtime
        events = await runtime.read_by_name(
            context_id, CONTEXT_CONTROLLED, after=LogPosition(0), limit=10
        )
        assert len(events) == 4
        assert [row[2].data.action.value for row in events] == [
            "pause",
            "resume",
            "pause",
            "resume",
        ]


@pytest.mark.anyio
async def test_public_sdk_pauses_current_work_then_resumes_a_new_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    responses = (
        execute_python_turn("Continue after this Step.", "completed_first_step = True"),
        execute_python_turn("Finish the Run.", "return 'done'"),
    )
    inference = _HoldingFirstInference(responses)
    with inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            runtime = _host_server_state(app).services.runtime
            async with Client.connect(
                "http://perdura.test",
                transport=ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    started = await client.contexts.create(
                        ContextCreateRequest(
                            instructions="Pause after the active Step settles, then resume.",
                            spec=ContextCreateSpec(
                                model_id="fake-model", mcp_servers=()
                            ),
                        ),
                        idempotency_key=IdempotencyKey("run:pause-boundary"),
                    )
                assert isinstance(started, Success), started
                invocation = started.unwrap()
                public_context_id = PublicContextId(invocation.context_id)
                context_id = ContextId(public_context_id.root)

                request_started = await anyio.to_thread.run_sync(
                    inference.first_request_started.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
                assert request_started, "The first Host inference request did not start"
                running = await runtime.snapshot(context_id)
                run_id = running.runs[0].invocation.run_id
                active_step = running.active_step(run_id)
                assert active_step is not None
                active_inference = tuple(
                    operation
                    for operation in running.operations.operations
                    if operation.phase is OperationPhase.EXECUTING
                    and isinstance(operation.origin, StepOperationOrigin)
                    and operation.origin.step_id == active_step.step_id
                )
                assert active_inference, (
                    "The held inference was not an active Operation"
                )

                paused_request = await client.contexts.pause(
                    public_context_id,
                    PublicContextControlRequest(
                        expected_revision=running.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("pause:active-step"),
                )
                assert isinstance(paused_request, Success), paused_request
                assert (
                    paused_request.unwrap().control_revision
                    == running.record.control_revision + 1
                )
                pausing = await _wait_for_host_run_phase(
                    runtime, context_id, run_id, RunPhase.PAUSING
                )
                assert pausing.run(run_id).phase is RunPhase.PAUSING
                assert pausing.active_step(run_id) == active_step
                assert any(
                    operation.phase is OperationPhase.EXECUTING
                    and operation.origin == active_inference[0].origin
                    for operation in pausing.operations.operations
                )

                inference.release_first_request.set()
                paused = await _wait_for_host_run_phase(
                    runtime, context_id, run_id, RunPhase.PAUSED
                )
                paused_run = paused.run(run_id)
                assert paused_run.attempt == running.run(run_id).attempt
                assert paused.active_step(run_id) is None
                opening_briefs_before_resume = await runtime.read_by_name(
                    context_id, RUN_OPENING_BRIEF, after=LogPosition(0), limit=100
                )

                resumed = await client.contexts.resume(
                    public_context_id,
                    PublicContextControlRequest(
                        expected_revision=paused.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("resume:active-step"),
                )
                assert isinstance(resumed, Success), resumed
                assert (
                    resumed.unwrap().control_revision
                    == paused.record.control_revision + 1
                )
                settled = await wait_for_context_state(
                    _host_server_state(app),
                    context_id=context_id,
                    predicate=lambda current: run_outcome(current).status
                    is not RunOutcomeStatus.PENDING,
                    what="the resumed Run's outcome",
                )
                assert settled.run(run_id) == paused_run
                final_run = settled.runs[-1]
                assert final_run.invocation.run_id != paused_run.invocation.run_id
                assert final_run.attempt == 1
                assert len(settled.steps) == 2
                opening_briefs_after_resume = await runtime.read_by_name(
                    context_id, RUN_OPENING_BRIEF, after=LogPosition(0), limit=100
                )
                assert {row[2].data.run_id for row in opening_briefs_after_resume} == {
                    row[2].data.run_id for row in opening_briefs_before_resume
                }
                assert (
                    opening_briefs_after_resume[: len(opening_briefs_before_resume)]
                    == opening_briefs_before_resume
                )
                assert inference.request_count == 2
                assert run_outcome(settled).status is RunOutcomeStatus.RETURNED
