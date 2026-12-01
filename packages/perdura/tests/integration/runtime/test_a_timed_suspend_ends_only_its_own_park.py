"""A timed suspend ends at its deadline or an earlier wake, and only its own park.

A real Host in the full and minus_w configurations runs a scripted model. An
Agent that prints and then suspends with a timeout is resumed by the deadline,
not by what it printed, and the goal it then returns stays returned. An Agent
resumed earlier by a person's message returns, and the deadline of the park that
message ended neither starts another execution nor reopens the goal.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
import yaml
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.ablation import AblationLevel
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_ANSWER = "the answer"
_RETURN = execute_python_turn("Returning the answer.", f"return {_ANSWER!r}")
_LEVELS = pytest.mark.parametrize(
    "level", [AblationLevel.FULL, AblationLevel.MINUS_W], ids=str
)


def _configure(root: Path, level: AblationLevel) -> None:
    root.mkdir(parents=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="Check once more, then answer.",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _completion(host: LaneHost, context_id: str, *, wait: bool) -> dict:
    response = await host.http.get(
        f"/api/v1/contexts/{context_id}/completion",
        params={"wait_for_result": wait},
    )
    assert response.status_code == 200, response.text
    report = response.json()
    assert isinstance(report, dict)
    return report


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Both fixed provider programs only print or return a literal; neither launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
@_LEVELS
async def test_a_printing_park_waits_for_its_deadline_and_the_return_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    timeout = 2.0
    root = tmp_path / level.value
    _configure(root, level)
    turns = (
        execute_python_turn(
            "Polling, then waiting.",
            f"print('polled')\nawait suspend(timeout={timeout})",
        ),
        _RETURN,
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create(host, f"printing-park-{level.value}")
            report = await _completion(host, context_id, wait=True)
            assert (report["status"], report["output"]) == ("returned", _ANSWER)

            state = host_server_state(host.app).services.runtime.resident_state(
                context_id
            )
            parked, resumed = state.steps
            parked_at = parked.terminal_at
            assert parked_at is not None
            # The printed output did not end the park: the deadline did.
            assert float(resumed.started_at) - float(parked_at) >= timeout * 0.9

            await anyio.sleep(timeout)
            later = await _completion(host, context_id, wait=False)
            assert (later["status"], later["output"]) == ("returned", _ANSWER)
            assert inference.request_count == len(turns)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Both fixed provider programs only suspend or return a literal; neither launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
@_LEVELS
async def test_a_park_a_message_ended_is_not_woken_again_by_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    timeout = 3.0
    root = tmp_path / level.value
    _configure(root, level)
    turns = (
        execute_python_turn(
            "Waiting for the person.", f"await suspend(timeout={timeout})"
        ),
        _RETURN,
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create(host, f"message-ended-park-{level.value}")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[0].phase is RunPhase.WAITING,
                what="the first execution to park",
            )
            await post_directed_message(host, context_id, "Go ahead and answer.")
            report = await _completion(host, context_id, wait=True)
            assert (report["status"], report["output"]) == ("returned", _ANSWER)

            await anyio.sleep(timeout + 1.0)
            later = await _completion(host, context_id, wait=False)
            assert (later["status"], later["output"]) == ("returned", _ANSWER)
            assert inference.request_count == len(turns)
            state = host_server_state(host.app).services.runtime.resident_state(
                context_id
            )
            assert len(state.runs) == 2
