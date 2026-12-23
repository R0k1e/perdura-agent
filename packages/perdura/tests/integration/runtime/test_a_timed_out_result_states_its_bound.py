"""A timed-out Shell invocation states its bound and what it had produced.

A real Task spawns a command that prints to both streams and then outlasts
its timeout, and its next CodeRun awaits the invocation. What that await
raises carries the timeout that applied and the output so far under the keys
a completed invocation's result uses.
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
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.handles")

_TIMEOUT_SECONDS = 2

_SPAWN_PROGRAM = execute_python_turn(
    "Start a command that outlasts its timeout.",
    f"""session = await shell.new_session()
slow_job = session.spawn(
    ["bash", "-c", "echo printed-out; echo printed-err >&2; sleep 60"],
    timeout={_TIMEOUT_SECONDS},
)""",
)

_READ_PROGRAM = execute_python_turn(
    "The command settled; read how.",
    """try:
    await slow_job
    observation_report = {"raised": None}
except Exception as exc:
    observation_report = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": str(exc.error.category.value),
        "details": exc.error.details,
        "operation_id": str(slow_job.operation_id),
    }
await session.close()
"""
    + written_report_return("observation_report"),
)


@pytest.mark.anyio
async def test_a_timed_out_shell_invocation_states_its_bound_and_output(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = module_temp_root / "timed-out-result" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_SPAWN_PROGRAM, _READ_PROGRAM),
    ) as (client, _inference):
        run = await execute_agent_program(
            client,
            "run a command past its timeout",
            permissions=PermissionRulesDraft(),
        )
        report = await read_written_json_object(
            store_root,
            ContextId(run.context_id),
            context="timed-out shell invocation",
        )

        assert report["raised"] == "OperationTimedOut"
        assert report["code"] == "shell_invocation_timed_out"
        assert report["category"] == "timeout"
        details = report["details"]
        assert isinstance(details, dict)
        stdout = details["stdout"]
        stderr = details["stderr"]
        assert isinstance(stdout, str)
        assert isinstance(stderr, str)
        assert details["timeout_seconds"] == _TIMEOUT_SECONDS
        assert details["still_running"] is False
        assert stdout == "printed-out"
        assert stderr == "printed-err"
