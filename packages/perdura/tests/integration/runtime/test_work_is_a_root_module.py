"""The WorkItem tool is the root module `work`, reached through the real runtime.

One Agent Run creates a WorkItem with `work.create`, drives it to completion and
returns. The same Run checks that the retired `task` module and its `task.work`
path are absent, with no alias.
"""

from __future__ import annotations

import pytest
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_object,
    owned_context_permissions,
)

_CREATE_PROGRAM = execute_python_turn(
    "Recording the commitment this Run makes.",
    """tracked = await work.create(
    goal="Write the tracked file.",
    refs=[opening_request],
    done_when=["the tracked file exists"],
)
await tracked.start()
from pathlib import Path

(Path(me.workspace) / "tracked.txt").write_text("tracked\\n", encoding="utf-8")
await tracked.complete()
report = {
    "task_module_present": "task" in globals(),
    "task_module_has_work": "task" in globals() and hasattr(globals()["task"], "work"),
    "file": (Path(me.workspace) / "tracked.txt").read_text(encoding="utf-8"),
}""",
    opening_reference=True,
)

_REPORT_PROGRAM = execute_python_turn(
    "Reporting where the WorkItem tool lives.",
    return_expression("report"),
)


@pytest.mark.asyncio(loop_scope="session")
async def test_work_create_runs_at_the_root_module_and_task_work_is_gone(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_CREATE_PROGRAM, _REPORT_PROGRAM))
    run = await execute_agent_program(
        host.sdk,
        "track one file through the work module",
        permissions=owned_context_permissions(),
    )

    report = json_object(run.output, context="work root module run output")
    assert report == {
        "task_module_present": False,
        "task_module_has_work": False,
        "file": "tracked\n",
    }


pytestmark = pytest.mark.contract_family("runtime.work")
