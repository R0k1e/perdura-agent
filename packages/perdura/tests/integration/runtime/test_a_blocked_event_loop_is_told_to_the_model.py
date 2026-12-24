"""Code that blocks its Agent's event loop is named to the model while it runs.

On a real Host a background CodeRun calls a blocking `time.sleep`. Past the
threshold the Runtime records which CodeRun holds the loop and at which line,
and the model is woken with that reminder while the code still runs.
"""

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.code_run_state import (
    CODE_LOOP_BLOCKED_SECONDS,
    CODE_RUN_STILL_RUNNING,
    CodeRunStillRunning,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.inference_prompt import blocked_loop_note


def _loop_reminders(state: ContextState) -> list[CodeRunStillRunning]:
    """The still-running reminders that name a blocked event loop."""

    reminders = (
        CodeRunStillRunning.model_validate(frame.body)
        for frame in state.inbox.all_entries()
        if frame.meta.name == CODE_RUN_STILL_RUNNING
    )
    return [item for item in reminders if item.blocked_loop_seconds is not None]


async def _wait_for_request_with(inference: QueuedInferenceServer, text: str) -> None:
    """Wait until a model request has carried `text` in its prompt."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while text not in json.dumps(inference.received_payloads):
            await anyio.sleep(0.2)


pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

# Long enough past the threshold for the monitor and the Host to see it.
_BLOCK_SECONDS = 11
# A busy loop: synchronous code that never yields to the event loop.
_BLOCK = (
    "import time\n"
    "end = time.monotonic() + 11\n"
    "while time.monotonic() < end:\n"
    "    pass\n"
    "'done'"
)


async def test_the_model_hears_which_code_run_blocks_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _BLOCK_SECONDS > CODE_LOOP_BLOCKED_SECONDS + 5
    assert f"+ {_BLOCK_SECONDS}\n" in _BLOCK
    turns = (
        code_tool_turn("Block the loop.", _BLOCK, background=True),
        "It runs.",
        "The loop is blocked by that code.",
        "It finished.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Block the loop")
            told = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(_loop_reminders(state)),
                what="the blocked loop to be told",
            )
            (reminder,) = _loop_reminders(told)
            assert reminder.blocked_loop_seconds >= CODE_LOOP_BLOCKED_SECONDS
            assert reminder.stopped_at is not None
            assert reminder.stopped_at.line in {3, 4}, reminder.stopped_at
            # The code still runs when the model is told.
            assert any(
                claim.claim_id == reminder.claim_id for claim in told.code_runs.running
            )
            note = blocked_loop_note(reminder)
            assert note is not None
            assert f"at line {reminder.stopped_at.line}" in note, note
            assert "asyncio.to_thread" in note and "cancel" in note, note
            # The woken inference's request carries that exact note.
            await _wait_for_request_with(inference, note)
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the blocking code to finish",
            )
