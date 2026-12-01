"""A Handle result the Agent's code already consumed is not echoed back.

Driven through a real Agent run:
the woken Step's recorded input is what the Agent read, so it is where a row
that only repeats what the code already holds would show up. The Run reads one
command's result in the Step that started it and parks on the other, which is
not ready, so both tests read the one Step that command's readiness wakes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.grounded_work_prelude import (
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.queued_inference import execute_python_turn, written_report_return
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

# The quick command is read in the Step that started it; the slow one is not,
# and the running WorkItem waits on it, so only the slow command's completion
# can wake the Task.
_READ_ONE_LEAVE_ONE_PROGRAM = execute_python_turn(
    "Start two shell commands and read the quick one now.",
    """session = await shell.new_session()
quick_job = await session.spawn(["bash", "-c", "printf quick"])
quick_out = await quick_job.get()
slow_job = await session.spawn(["bash", "-c", "sleep 2; printf slow"])
observation_report = {
    "quick_operation_id": str(quick_job.operation_id),
    "slow_operation_id": str(slow_job.operation_id),
}
await scenario_work.wait(slow_job)
await suspend()""",
)

_FINISH_READ_PROGRAM = execute_python_turn(
    "The slow command is ready.",
    """observation_report["slow_stdout"] = (await slow_job.get())["stdout"]
await session.close()
await scenario_work.cancel()
"""
    + written_report_return("observation_report"),
)


def _named(items: object, name: str) -> tuple[dict[str, JsonValue], ...]:
    assert isinstance(items, tuple)
    return tuple(
        item.message.data for item in items if str(item.message.meta.name) == name
    )


def _pending_handle_acknowledgements(
    tool_rows: tuple[dict[str, JsonValue], ...],
) -> tuple[dict[str, JsonValue], ...]:
    return tuple(
        row
        for row in tool_rows
        if isinstance(gist := row.get("gist"), dict) and gist.get("result") == "pending"
    )


def _tool_rows(items: object) -> tuple[dict[str, JsonValue], ...]:
    assert isinstance(items, tuple)
    return tuple(
        item.message.data
        for item in items
        if str(item.message.meta.name).endswith(".tool_result")
    )


async def _woken_by_the_unread_command(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    store_root = root / "read-and-unread"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=grounded_programs(
            _READ_ONE_LEAVE_ONE_PROGRAM,
            _FINISH_READ_PROGRAM,
        ),
    ) as (client, _inference):
        run = await execute_agent_program(
            client, "read one handle, leave one", permissions=_OWNED_CONTEXT_PERMISSIONS
        )
        steps = await read_test_context_steps(store_root, run.context_id)
        woken_step = await read_test_context_step_context(
            store_root,
            run.context_id,
            steps[GROUNDED_WORK_PRELUDE_STEPS + 1].step_id,
        )
        report = await read_written_json_object(
            store_root, run.context_id, context="consumed handle run output"
        )
    items = woken_step.mailbox_items
    tool_rows = _tool_rows(items)
    operation_ids: list[JsonValue] = [
        operation_id
        for operation_id in sorted(
            str(ready["operation_id"]) for ready in _named(items, "handle.ready")
        )
    ]
    pending_acknowledgements: list[JsonValue] = [
        row for row in _pending_handle_acknowledgements(tool_rows)
    ]
    failed_reads: list[JsonValue] = [row for row in tool_rows if row.get("error")]
    observation: JsonObject = {
        "report": report,
        "ready_operation_ids": operation_ids,
        "pending_handle_acknowledgements": pending_acknowledgements,
        "failed_reads": failed_reads,
    }
    return observation


async def _woken_step(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[JsonObject, list[str]]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _woken_by_the_unread_command(attempt_root, monkeypatch),
    )
    report = observation["report"]
    ready = observation["ready_operation_ids"]
    assert isinstance(report, dict)
    assert isinstance(ready, list)
    return observation, [str(operation_id) for operation_id in ready]


@pytest.mark.anyio
async def test_a_result_read_in_its_step_is_not_echoed_and_an_unread_one_wakes(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation, ready_operation_ids = await _woken_step(module_temp_root, monkeypatch)
    report = observation["report"]
    assert isinstance(report, dict)

    # The quick result was read in the Step that started it, so its readiness
    # is no news; the slow one was not read, and it is what woke this Step.
    assert ready_operation_ids == [str(report["slow_operation_id"])]
    assert observation["pending_handle_acknowledgements"] == []
    assert report["slow_stdout"] == "slow"


@pytest.mark.anyio
async def test_a_step_parked_on_a_not_ready_handle_says_which(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation, ready_operation_ids = await _woken_step(module_temp_root, monkeypatch)
    report = observation["report"]
    assert isinstance(report, dict)

    slow_operation_id = str(report["slow_operation_id"])
    assert report["slow_stdout"] == "slow"
    assert ready_operation_ids == [slow_operation_id]
    assert observation["failed_reads"] == []
