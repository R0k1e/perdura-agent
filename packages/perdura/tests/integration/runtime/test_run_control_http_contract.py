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
from perdura.api.http.deps import (
    SERVER_STATE_KEY,
    HostServerState,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.control import CONTEXT_CONTROLLED
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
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
        execute_python_turn(
            "This cancelled response must not execute.", "discarded = True"
        ),
        execute_python_turn("Finish the resumed request.", "'done'"),
        "Finished.",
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
                            instructions="Pause the held inference, then resume its original input.",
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
                admission = running.code_runs.active_inference()
                assert admission is not None
                assert admission.lifecycle is not None
                assert admission.lifecycle.phase is InferencePhase.QUEUED
                assert not running.runs
                assert not running.code_runs.records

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
                paused = await runtime.snapshot(context_id)
                paused_admission = paused.code_runs.inference_admission(
                    admission.origin.operation_id
                )
                assert paused_admission is not None
                assert paused_admission.lifecycle is not None
                assert paused_admission.lifecycle.phase is InferencePhase.PAUSED
                assert paused.code_runs.active_inference() is None
                assert (
                    paused.record.control_inference_id == admission.origin.operation_id
                )
                assert paused.record.control_execution_id is None
                assert not paused.code_runs.records
                inference.release_first_request.set()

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
                    predicate=lambda current: len(current.code_runs.admissions) == 2
                    and current.code_runs.active_inference() is None
                    and run_outcome(current).status is not RunOutcomeStatus.PENDING,
                    what="the resumed Inference's outcome",
                )
                assert settled.code_runs.admissions[0] == paused_admission
                final = settled.code_runs.admissions[-1]
                assert final.origin.operation_id != admission.origin.operation_id
                assert final.continued_from == admission.origin.operation_id
                assert (
                    final.origin.input_message_id == admission.origin.input_message_id
                )
                assert final.request_message_id == settled.record.control_message_id
                assert (
                    settled.record.control_inference_id == admission.origin.operation_id
                )
                assert settled.record.control_execution_id is None
                assert final.lifecycle is not None
                assert final.lifecycle.phase is InferencePhase.SUCCEEDED
                assert not settled.runs
                assert not settled.steps
                assert len(settled.code_runs.records) == 1
                assert inference.request_count == 3
                assert run_outcome(settled).status is RunOutcomeStatus.RETURNED
