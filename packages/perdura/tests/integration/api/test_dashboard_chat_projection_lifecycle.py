"""Real Host and browser regression for Context chat across execution stops."""

from __future__ import annotations

import time
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import run_outcome
from helpers.host_context_observation import wait_for_context_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_PREPARE_REVIEW = "Wait so Chat can observe a later message."
_PARK_AFTER_MESSAGE = "Acknowledge the new Chat message."
_FINISH = code_tool_turn("Finish after the recorded wait.", '"Completed"')

# Hold both model calls long enough for the browser to observe each active
# Inference before the code or plain text response concludes it.
_WORKING_WINDOW_SECONDS = 2.0


class _SlowAnswerInferenceServer(QueuedInferenceServer):
    """Hold the model call that answers the Chat message open for a while."""

    def __init__(
        self,
        responses: tuple[ScriptedTurn, ...],
        *,
        hold_responses: tuple[ScriptedTurn, ...],
    ) -> None:
        super().__init__(responses)
        self._hold_responses = hold_responses

    def _select_response(self) -> ScriptedTurn:
        response = super()._select_response()
        if any(response is held for held in self._hold_responses):
            time.sleep(_WORKING_WINDOW_SECONDS)
        return response


class _ChatObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    phases: tuple[RunPhase, ...]
    chat_open: bool
    no_reload: bool
    body_url_preserved: bool
    exact_inference_open: bool
    draft_retained: bool
    message_statuses: tuple[int, ...]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in chatProjectionLifecycleFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def _observe(
    *,
    base_url: str,
    token: str,
    context_id: str,
    run_id: str,
) -> _ChatObservation:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/chatProjectionLifecycleFlow.mjs",
            base_url,
            context_id,
            run_id,
        ],
        env={**subprocess_environment(), "PERDURA_TEST_API_TOKEN": token},
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "test_dashboard_chat_projection_lifecycle._observe: "
            f"reason=browser runner exited with {completed.returncode}; "
            f"context=stderr={completed.stderr.decode('utf-8')[-4000:]!r}"
        )
    return _ChatObservation.model_validate_json(completed.stdout)


async def test_context_chat_clears_working_across_executions_without_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exact receiver retains chat through execution, wait and settlement."""
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    with _SlowAnswerInferenceServer(
        (
            "Setup verification succeeded.",
            _PREPARE_REVIEW,
            _PARK_AFTER_MESSAGE,
            _FINISH,
            "Completed.",
        ),
        hold_responses=(_PARK_AFTER_MESSAGE, _FINISH),
    ) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = getattr(app.state, SERVER_STATE_KEY)
            if not isinstance(state, HostServerState):
                raise TypeError(
                    "test_dashboard_chat_projection_lifecycle: "
                    f"reason=unexpected Host state {type(state).__name__}"
                )
            async with serve_http_app(app) as base_url:
                async with (
                    Client.connect(base_url, token=http_app_token(app)) as sdk,
                    served_app_client(base_url, token=http_app_token(app)) as raw,
                ):
                    setup_config = await raw.post(
                        "/ui-api/v1/setup/config",
                        headers={
                            "Idempotency-Key": "dashboard-chat-projection-lifecycle-setup"
                        },
                        json={
                            "models": {
                                "default_model_id": "fake-model",
                                "models": [
                                    {
                                        "model_id": "fake-model",
                                        "model_name": "fake-model",
                                        "protocol": "openai",
                                        "api_base": f"http://127.0.0.1:{inference.port}/v1",
                                        "api_key": "local-test-key",  # pragma: allowlist secret
                                    }
                                ],
                            }
                        },
                    )
                    assert setup_config.status_code == 200, setup_config.text
                    setup_completion = await raw.post(
                        "/ui-api/v1/setup/complete",
                        headers={
                            "Idempotency-Key": "dashboard-chat-projection-lifecycle-complete"
                        },
                    )
                    assert setup_completion.status_code == 200, setup_completion.text
                    started_result = await sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Wait for Chat input, then finish with Completed.",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey(
                            "dashboard-chat-projection-lifecycle-run"
                        ),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    parked = await wait_for_context_state(
                        state,
                        context_id=str(started.context_id),
                        predicate=lambda snapshot: bool(inference_read_facts(snapshot))
                        and any(
                            note.text == _PREPARE_REVIEW
                            for note in snapshot.code_runs.notes
                        ),
                        what="the initial Context execution waiting for Chat input",
                    )
                    initial_execution_id = str(
                        inference_read_facts(parked)[-1].inference_id
                    )
                observation = await _observe(
                    token=http_app_token(app),
                    base_url=base_url,
                    context_id=str(started.context_id),
                    run_id=initial_execution_id,
                )
                finished = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: len(
                        facts := inference_read_facts(snapshot)
                    )
                    == 3
                    and facts[-1].phase is RunPhase.SUCCEEDED,
                    what="three independent Chat executions with a returned Context goal",
                )
                facts = inference_read_facts(finished)
                assert tuple(fact.phase for fact in facts) == (
                    RunPhase.SUCCEEDED,
                    RunPhase.SUCCEEDED,
                    RunPhase.SUCCEEDED,
                )
                assert len({fact.inference_id for fact in facts}) == 3
                completion = run_outcome(finished)
                assert completion.status.value == "returned"
                assert completion.output == "Completed"

    assert inference.exhausted_requests == 0
    assert observation.chat_open
    assert observation.no_reload
    assert len(observation.phases) == 4
    assert observation.phases[0] in {RunPhase.QUEUED, RunPhase.RUNNING}
    assert observation.phases[1] is RunPhase.SUCCEEDED
    assert observation.phases[2] in {RunPhase.QUEUED, RunPhase.RUNNING}
    assert observation.phases[3] is RunPhase.SUCCEEDED
    assert observation.body_url_preserved
    assert observation.exact_inference_open
    assert observation.draft_retained
    assert observation.message_statuses == (200, 200)


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
