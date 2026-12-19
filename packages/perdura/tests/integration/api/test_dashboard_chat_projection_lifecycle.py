"""Real Host and browser regression for Context chat across execution stops."""

from __future__ import annotations

import time
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import wait_for_store_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_PREPARE_REVIEW = execute_python_turn(
    "Wait so Chat can observe a later message.",
    """await suspend()""",
)

_PARK_AFTER_MESSAGE = execute_python_turn(
    "Acknowledge the new Chat message.",
    """await suspend()""",
)

# How long the model call that answers the Chat message is held open. Its execution
# has an active Step for that whole decision, so the browser can observe its
# canonical running phase before it stops waiting; a Step does not wait, so the window
# is the model's, not the Step's.
_WORKING_WINDOW_SECONDS = 2.0


class _SlowAnswerInferenceServer(QueuedInferenceServer):
    """Hold the model call that answers the Chat message open for a while."""

    def __init__(
        self, responses: tuple[ScriptedTurn, ...], *, hold_response: ScriptedTurn
    ) -> None:
        super().__init__(responses)
        self._hold_response = hold_response

    def _select_response(self) -> ScriptedTurn:
        response = super()._select_response()
        if response is self._hold_response:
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
    store_root = tmp_path / "instance"
    with _SlowAnswerInferenceServer(
        (
            "Setup verification succeeded.",
            _PREPARE_REVIEW,
            _PARK_AFTER_MESSAGE,
            execute_python_turn(
                "Finish after the recorded wait.", 'return "Completed"'
            ),
        ),
        hold_response=_PARK_AFTER_MESSAGE,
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
                        predicate=lambda snapshot: bool(snapshot.runs)
                        and snapshot.runs[-1].phase is RunPhase.WAITING,
                        what="the initial Context execution waiting for Chat input",
                    )
                    initial_execution_id = str(parked.runs[-1].invocation.run_id)
                observation = await _observe(
                    token=http_app_token(app),
                    base_url=base_url,
                    context_id=str(started.context_id),
                    run_id=initial_execution_id,
                )
                async with Client.connect(base_url, token=http_app_token(app)) as sdk:
                    completion = await wait_for_store_completion(
                        store_root, ContextId(started.context_id)
                    )
                    assert isinstance(completion, Success), completion
                    assert completion.unwrap().status.value == "returned"
                    assert completion.unwrap().output == "Completed"
                finished = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: len(snapshot.runs) == 3
                    and snapshot.runs[-1].phase is RunPhase.SUCCEEDED,
                    what="three independent Chat executions with a returned Context goal",
                )
                assert tuple(run.phase for run in finished.runs) == (
                    RunPhase.WAITING,
                    RunPhase.WAITING,
                    RunPhase.SUCCEEDED,
                )
                assert len({run.invocation.run_id for run in finished.runs}) == 3

    assert inference.exhausted_requests == 0
    assert observation.chat_open
    assert observation.no_reload
    assert observation.phases == (
        RunPhase.RUNNING,
        RunPhase.WAITING,
        RunPhase.SUCCEEDED,
    )
    assert observation.body_url_preserved
    assert observation.exact_inference_open
    assert observation.draft_retained
    assert observation.message_statuses == (200, 200)


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
