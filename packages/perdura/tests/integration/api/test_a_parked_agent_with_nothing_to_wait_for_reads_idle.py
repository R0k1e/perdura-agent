"""An Agent parked with nothing to await is idle, not waiting.

A bare `suspend()` registers no wait, so a personal Agent that had answered and
parked read "Waiting" with no subject. The Dashboard states an Agent idle
exactly when its park awaits only someone speaking, on every surface.
"""

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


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


async def test_a_park_awaiting_nothing_reads_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        (
            execute_python_turn(
                "Start a helper and park.",
                'helper = await agents.create("Park.")\nawait suspend()',
            ),
            execute_python_turn("Park.", "await suspend()"),
        ),
    ) as inference:
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Delegate",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("a-park-awaiting-nothing"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the parent to park after starting its helper",
            )
            # The helper asks for its own first turn concurrently with the parent's
            # park; the next scripted turns belong to the parent only once the
            # helper has taken its turn.
            await inference.await_script_consumed()

            inference.enqueue_response(
                execute_python_turn(
                    "Close the helper and park.",
                    "await helper.close()\nawait suspend()",
                )
            )
            # The closed helper's readiness may wake the parent once more; it parks again.
            inference.enqueue_response(
                execute_python_turn("Park again.", "await suspend()")
            )
            await post_directed_message(host, context_id, "Stop the helper.")
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: len(state.runs) > 1
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the parent to park after closing its helper",
            )
            await _settles_to(host, context_id, (True, True))


async def test_a_park_with_a_pending_deadline_still_reads_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Park for an hour.", "await suspend(timeout=3600)"),),
    ):
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Wait for an hour",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("a-park-with-a-deadline"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the Agent to park with a deadline",
            )
            assert await _states(host, context_id) == (False, False)
