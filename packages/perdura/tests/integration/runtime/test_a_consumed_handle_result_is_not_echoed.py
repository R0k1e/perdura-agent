"""A Handle result the Agent's code already consumed is not echoed back.

Driven through a real Agent: one CodeRun reads a quick command's result at
once and leaves a slow command running; a background CodeRun awaits the slow
one. The inference ends, so only an Inbox input can start the next one. The
inputs the model received are where a row that only repeats what the code
already holds would show up.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.native_inference_inputs import native_current_inputs
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    observed_once,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()


pytestmark = [
    pytest.mark.xdist_group("consumed-handle-result"),
    pytest.mark.contract_family("runtime.handles"),
]

_OBSERVATION_KEY = "consumed-handle-result"

# The quick command is read in the CodeRun that started it; the slow one is
# left running.
_READ_ONE_LEAVE_ONE_PROGRAM = execute_python_turn(
    "Start two shell commands and read the quick one now.",
    """session = await shell.new_session()
quick_job = session.spawn(["bash", "-c", "printf quick"])
quick_out = await quick_job
slow_job = await session.spawn(["bash", "-c", "sleep 2; printf slow"]).handle()
observation_report = {
    "quick_operation_id": str(quick_job.operation_id),
    "slow_operation_id": str(slow_job.operation_id),
}""",
)

# A background CodeRun awaits the slow command; its settlement is what wakes.
_AWAIT_SLOW_PROGRAM = code_tool_turn(
    "Await the slow command in the background.",
    """observation_report["slow_stdout"] = (await slow_job)["stdout"]
await session.close()""",
    background=True,
    notify="always",
)

# The inference ends here, so only an Inbox input can start the next one.
_PARK_REPLY = "Waiting for the slow command."

_REPORT_PROGRAM = execute_python_turn(
    "The slow command is ready.",
    written_report_return("observation_report"),
)


def _later_inputs(inputs: list[dict[str, object]]) -> list[dict[str, object]]:
    """Every input after the opening one, each once."""

    seen: list[dict[str, object]] = []
    for current in inputs:
        if "opening" in current or current in seen:
            continue
        seen.append(current)
    return seen


async def _woken_by_the_unread_command(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    store_root = root / "read-and-unread"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(
            _READ_ONE_LEAVE_ONE_PROGRAM,
            _AWAIT_SLOW_PROGRAM,
            _PARK_REPLY,
            _REPORT_PROGRAM,
        ),
    ) as (client, inference):
        run = await execute_agent_program(
            client, "read one handle, leave one", permissions=_OWNED_CONTEXT_PERMISSIONS
        )
        await inference.await_script_consumed()
        await wait_for_context_completion(client, run.context_id)
        report = await read_written_json_object(
            store_root, run.context_id, context="consumed handle run output"
        )
        later: list[JsonValue] = json.loads(
            json.dumps(_later_inputs(native_current_inputs(inference)))
        )
    observation: JsonObject = {"report": report, "later_inputs": later}
    return observation


async def _observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[JsonObject, list[JsonValue]]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _woken_by_the_unread_command(attempt_root, monkeypatch),
    )
    report = observation["report"]
    later = observation["later_inputs"]
    assert isinstance(report, dict)
    assert isinstance(later, list)
    return report, later


@pytest.mark.anyio
async def test_a_result_read_in_its_step_is_not_echoed_and_an_unread_one_wakes(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, later = await _observation(module_temp_root, monkeypatch)

    # The quick result was read by the code that started it, and the slow one
    # by the background CodeRun: neither command is news of its own. The one
    # input after the opening is that CodeRun's settlement.
    assert len(later) == 1, later
    (woken,) = later
    assert isinstance(woken, dict) and "code_run_settled" in woken, woken
    rendered = json.dumps(later)
    assert str(report["quick_operation_id"]) not in rendered
    assert str(report["slow_operation_id"]) not in rendered
    assert report["slow_stdout"] == "slow"


@pytest.mark.anyio
async def test_a_step_parked_on_a_not_ready_handle_says_which(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, later = await _observation(module_temp_root, monkeypatch)

    # The code awaited a command that was not ready yet and received its value
    # once it was.
    assert report["slow_stdout"] == "slow"
    assert report["quick_operation_id"] != report["slow_operation_id"]
    assert all("handle_ready" not in json.dumps(item) for item in later)
