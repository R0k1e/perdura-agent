"""WAIT-VIEW-008 and WAIT-VIEW-009 through a real Agent run.

The Handle remains bound across Steps, with a fixed state row, and its later
``handle.ready`` item matches the operation identity the Agent holds.
"""

from __future__ import annotations

import re

import pytest
from helpers.grounded_work_prelude import grounded_programs
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
)
from perdura.abi.notice.agent_context import AgentDataPlaneSectionKind
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()


pytestmark = [
    pytest.mark.xdist_group("handle-operation-id"),
    pytest.mark.contract_family("runtime.handles"),
]

# quick_job settles first and wakes the Task; slow_job is still pending then, so
# the Step that wakes renders a [Handles] row for it. The sleep only has to
# outlast the wake, not to be a guess about how long the command takes.
_START_PROGRAM = execute_python_turn(
    "Start one quick and one slow shell command.",
    """session = await shell.new_session()
quick_job = await session.spawn(["bash", "-c", "printf quick"])
slow_job = await session.spawn(["bash", "-c", "sleep 5; printf slow"])
slow_operation_id = str(slow_job.operation_id)
await scenario_work.wait(quick_job)
await suspend()""",
)

# KEEP: previous turn await suspend(); unique assertion is this Step's [Handles] row.
_CONSUME_QUICK_READY_PROGRAM = execute_python_turn(
    "The quick command is ready.",
    """await suspend()""",
)

# KEEP: previous turn await suspend(); unique assertion is the following Step's handle.ready item.
_WAIT_FOR_SLOW_PROGRAM = execute_python_turn(
    "The slow command is still pending; wait for it.",
    """await scenario_work.wait(slow_job)
await suspend()""",
)

_FINISH_PROGRAM = execute_python_turn(
    "The slow command is ready; report the id the Agent holds.",
    """await session.close()
await scenario_work.complete()
observation_report = {
    "held_operation_id": str(slow_job.operation_id),
    "start_operation_id": slow_operation_id,
}
"""
    + written_report_return("observation_report"),
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_handles_id_is_the_same_in_agent_code_its_row_and_its_ready_item(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(
        grounded_programs(
            _START_PROGRAM,
            _CONSUME_QUICK_READY_PROGRAM,
            _WAIT_FOR_SLOW_PROGRAM,
            _FINISH_PROGRAM,
        )
    )
    run = await execute_agent_program(
        host.sdk,
        "exercise the handle operation id",
        permissions=_OWNED_CONTEXT_PERMISSIONS,
    )
    steps = await host.read(read_test_context_steps, run.context_id)
    step_contexts = [
        await host.read(read_test_context_step_context, run.context_id, step.step_id)
        for step in steps
    ]

    report = await host.read(
        read_written_json_object,
        run.context_id,
        context="handle operation id run output",
    )
    operation_id = str(report["held_operation_id"])
    assert operation_id
    assert report["start_operation_id"] == operation_id

    slow_rows = tuple(
        row
        for context in step_contexts
        for section in context.data_plane_sections or ()
        if section.kind == AgentDataPlaneSectionKind.HANDLES
        for row in section.body.splitlines()
        if row.startswith("slow_job:")
    )
    assert slow_rows
    for row in slow_rows:
        declaration, state = row.split("  # ", 1)
        assert declaration == "slow_job: ShellInvocationHandle"
        fields = dict(field.split("=", 1) for field in state.split())
        assert fields["status"] in {"running", "succeeded"}
        assert re.fullmatch(r"[0-9.]+s", fields["elapsed"])
        assert fields["read"] == "false"
        assert fields["reference"] == "present"

    ready_items = tuple(
        item.message
        for context in step_contexts
        for item in context.mailbox_items or ()
        if str(item.message.meta.name) == "handle.ready"
        and str(item.message.data["operation_id"]) == operation_id
    )
    assert len(ready_items) == 1
