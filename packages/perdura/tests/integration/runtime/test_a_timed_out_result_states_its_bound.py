"""A timed-out Shell invocation states its bound and what it had produced.

A real Task spawns a command that prints to both streams and then outlasts
its timeout, parks on the Handle, and is woken by the readiness. What it reads
there, and what ``get()`` raises, carry the timeout that applied and the
output so far under the keys a completed invocation's result uses.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import read_test_context_step_context, read_test_context_steps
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
slow_job = await session.spawn(
    ["bash", "-c", "echo printed-out; echo printed-err >&2; sleep 60"],
    timeout={_TIMEOUT_SECONDS},
)
await suspend()""",
)

_READ_PROGRAM = execute_python_turn(
    "The command settled; read how.",
    """try:
    await slow_job.get()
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
        steps = await read_test_context_steps(store_root, ContextId(run.context_id))
        woken_step = await read_test_context_step_context(
            store_root,
            ContextId(run.context_id),
            steps[1].step_id,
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

        assert woken_step.mailbox_items is not None
        (readiness,) = (
            item.message.data
            for item in woken_step.mailbox_items
            if str(item.message.meta.name) == "handle.ready"
            and item.message.data["operation_id"] == report["operation_id"]
        )
        assert readiness["status"] == "timed_out"
        sentence = readiness["error_sentence"]
        assert isinstance(sentence, str)
        assert stdout in sentence
        assert stderr in sentence
        assert str(_TIMEOUT_SECONDS) in sentence
