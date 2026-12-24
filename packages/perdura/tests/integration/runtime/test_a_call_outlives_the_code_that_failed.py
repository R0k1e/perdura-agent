"""A running call does not belong to the code that started it.

A real Agent starts a slow shell command and its code then fails. The command
keeps running, and a later CodeRun awaits it and receives its value.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn, written_report_return
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.plugin.permission import PermissionRulesDraft

pytestmark = [pytest.mark.contract_family("runtime.handles")]

_START_AND_FAIL_PROGRAM = execute_python_turn(
    "Start a slow command, then fail.",
    """session = await shell.new_session()
slow_job = await session.spawn(["bash", "-c", "sleep 2; printf slow"]).handle()
raise RuntimeError("the code fails while its command runs")""",
)

_AWAIT_PROGRAM = execute_python_turn(
    "Await the command the failed code started.",
    """report = {"slow_stdout": (await slow_job)["stdout"]}
await session.close()
"""
    + written_report_return("report"),
)


@pytest.mark.anyio
async def test_a_command_started_by_failed_code_is_awaited_by_later_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_START_AND_FAIL_PROGRAM, _AWAIT_PROGRAM),
    ) as (client, _inference):
        run = await execute_agent_program(
            client, "outlive the failed code", permissions=PermissionRulesDraft()
        )
        report = await read_written_json_object(
            store_root, run.context_id, context="outliving command"
        )

    assert report == {"slow_stdout": "slow"}
