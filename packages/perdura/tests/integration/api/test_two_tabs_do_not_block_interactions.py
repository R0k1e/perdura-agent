"""Six different Dashboard workspaces retain ordinary request capacity."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_context_observation import parked as parked_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import HostServerState
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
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

_CHOICE_PROGRAM = execute_python_turn(
    "Ask the operator to pick a color.",
    """choice = me.dashboard.request_choice(
    "Choose color",
    "Pick one color.",
    question="Red or blue?",
    options=[{"value": "blue", "label": "Blue"}, {"value": "red", "label": "Red"}],
)
await choice.handle()
"""
    + return_expression(),
)
_WAIT_PROGRAM = execute_python_turn(
    "Wait for the next operator message.", return_expression()
)
_DONE_PROGRAM = execute_python_turn(
    "Finish after the operator acted.", return_expression("True")
)


def _failed(snapshot: ContextState) -> bool:
    return any(fact.phase is RunPhase.FAILED for fact in inference_read_facts(snapshot))


class _BrowserObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    choice_status: int
    send_status: int
    choice_peer_open: bool
    send_peer_open: bool
    directory_status: int
    open_tabs: int
    live_streams: int
    leader_handoff: bool
    closed_subscription_released: bool
    directory_ms: float
    send_ms: float


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in twoTabsDoNotBlockInteractionsFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def _observe(
    *,
    base_url: str,
    token: str,
    choice_context_id: str,
    send_context_id: str,
    extra_context_ids: list[str],
    home: Path,
) -> _BrowserObservation:
    browser_environment = subprocess_environment()
    completed = await anyio.run_process(
        [
            "node",
            "apps/dashboard-web/tests/integration/twoTabsDoNotBlockInteractionsFlow.mjs",
            base_url,
            choice_context_id,
            send_context_id,
            *extra_context_ids,
        ],
        env={**browser_environment, "HOME": str(home), "PERDURA_TEST_API_TOKEN": token},
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "test_two_tabs_do_not_block_interactions._observe: "
            f"reason=browser runner exited with {completed.returncode}; "
            f"context=stderr={completed.stderr.decode('utf-8')[-4000:]!r}"
        )
    return _BrowserObservation.model_validate_json(completed.stdout)


async def _complete_setup(raw: object, inference_port: int) -> None:
    setup_config = await raw.post(
        "/ui-api/v1/setup/config",
        headers={"Idempotency-Key": "two-tabs-do-not-block-setup"},
        json={
            "models": {
                "default_model_id": "fake-model",
                "models": [
                    {
                        "model_id": "fake-model",
                        "model_name": "fake-model",
                        "protocol": "openai",
                        "api_base": f"http://127.0.0.1:{inference_port}/v1",
                        "api_key": "local-test-key",  # pragma: allowlist secret
                    }
                ],
            }
        },
    )
    setup_config.raise_for_status()
    setup_completion = await raw.post(
        "/ui-api/v1/setup/complete",
        headers={"Idempotency-Key": "two-tabs-do-not-block-complete"},
    )
    setup_completion.raise_for_status()


async def _create_waiting_context(
    sdk: Client,
    state: HostServerState,
    *,
    instructions: str,
    idempotency_key: str,
) -> str:
    started_result = await sdk.contexts.create(
        ContextCreateRequest(
            instructions=instructions,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=[],
            ),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    parked = await wait_for_context_state(
        state,
        context_id=str(started.context_id),
        predicate=lambda snapshot: parked_state(snapshot) or _failed(snapshot),
        what=f"the Context waiting for the operator ({instructions})",
    )
    assert not _failed(parked), describe_context_progress(parked)
    return str(started.context_id)


async def test_six_dashboard_tabs_complete_send_read_and_request_choice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six distinct live workspace documents leave capacity for send and reads."""
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            "Setup verification succeeded.",
            _CHOICE_PROGRAM,
            _WAIT_PROGRAM,
            *([_WAIT_PROGRAM] * 4),
            _DONE_PROGRAM,
            _DONE_PROGRAM,
        ),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with serve_http_app(app) as base_url:
                async with (
                    Client.connect(base_url, token=http_app_token(app)) as sdk,
                    served_app_client(base_url, token=http_app_token(app)) as raw,
                ):
                    await _complete_setup(raw, inference.port)
                    choice_context_id = await _create_waiting_context(
                        sdk,
                        state,
                        instructions="Hold a color choice for the operator.",
                        idempotency_key="two-tabs-choice-context",
                    )
                    send_context_id = await _create_waiting_context(
                        sdk,
                        state,
                        instructions="Wait for a follow-up Channel message.",
                        idempotency_key="two-tabs-send-context",
                    )
                    extra_context_ids = [
                        await _create_waiting_context(
                            sdk,
                            state,
                            instructions=f"Wait in extra workspace {index}.",
                            idempotency_key=f"six-tabs-extra-{index}",
                        )
                        for index in range(4)
                    ]
                home = tmp_path / "browser-home"
                home.mkdir()
                observation = await _observe(
                    base_url=base_url,
                    token=http_app_token(app),
                    choice_context_id=choice_context_id,
                    send_context_id=send_context_id,
                    extra_context_ids=extra_context_ids,
                    home=home,
                )
                # Keep the actual browser outcome available even if teardown
                # raises, and settle both effects accepted by those UI actions.
                print(observation.model_dump_json())
                for context_id in (choice_context_id, send_context_id):
                    before = state.services.runtime.resident_state(
                        ContextId(context_id)
                    )
                    print(describe_context_progress(before))
                    # An Inference before the action already returned None;
                    # only the one reading the action finishes with True.
                    completed = await wait_for_context_state(
                        state,
                        context_id=context_id,
                        predicate=lambda snapshot: (
                            (outcome := run_outcome(snapshot)).status
                            is RunOutcomeStatus.RETURNED
                            and outcome.output is True
                        )
                        or _failed(snapshot),
                        what="the actual browser action's inference to settle",
                    )
                    outcome = run_outcome(completed)
                    assert outcome.status is RunOutcomeStatus.RETURNED, (
                        describe_context_progress(completed)
                    )
                    assert outcome.output is True, outcome

    assert observation.closed_subscription_released
    assert observation.leader_handoff
    assert observation.live_streams == 1
    assert observation.open_tabs == 6
    assert observation.directory_status == 200
    assert observation.choice_status == 200
    assert observation.send_status == 200
    assert observation.choice_peer_open
    assert observation.send_peer_open


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
