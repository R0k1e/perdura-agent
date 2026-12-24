"""A shell result returns whole to the code that awaits it.

A real Agent starts shell commands across CodeRuns. Synchronous reads, a
command read in a later CodeRun and caught failures return their values to
code; a refusal at a file boundary raises its typed failure and invents no
approval request. The report retains those values for comparison.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import read_test_context_state
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    written_report_turn,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()


pytestmark = [
    pytest.mark.xdist_group("readiness-delivers-its-result"),
    pytest.mark.contract_family("runtime.handles"),
]

_LONG_OUTPUT_CHARACTERS = 20_000
_LONG_COMMAND = [
    "bash",
    "-c",
    f"yes x | head -c {_LONG_OUTPUT_CHARACTERS}",
]


# The first CodeRun starts four commands: one it leaves to a later CodeRun,
# the same command read at once as its counterpart, one the sandbox refuses at
# a file boundary, and one that only exits non-zero.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed shell probes using yes/head, an outside write, exit and sleep; interpolation is the test-owned output argv, with no dependency installation.",
)
def _build_start_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Start shell commands and read only some of them.",
        f"""session = await shell.new_session()
long_job = session.spawn({_LONG_COMMAND!r})
counterpart_job = session.spawn({_LONG_COMMAND!r})
counterpart = await counterpart_job
observed = await counterpart_job.observe()
output_lines = await counterpart_job.history(limit=40)
denied_job = session.spawn(
    ["bash", "-c", "printf x > /etc/perdura-readiness-denied.txt"]
)
plain = await (session.spawn(["bash", "-c", "exit 3"]))
await (session.spawn(["bash", "-c", "sleep 0.5"]))
invocations = await session.history()
observation_report = {{
    "counterpart": counterpart,
    "observed": observed,
    "output_lines": output_lines,
    "invocations": invocations,
    "plain": plain,
    "long_operation_id": str(long_job.operation_id),
    "denied_operation_id": str(denied_job.operation_id),
}}""",
    )


_START_PROGRAM = _build_start_program()

# The next CodeRun reads both results: the value returns to code and the
# refusal raises with its recorded evidence; a stderr-classified boundary
# failure cannot invent an approval request.
_READ_DELIVERED_PROGRAM = execute_python_turn(
    "Read the results of both commands.",
    """observation_report["long_value"] = await long_job
try:
    await denied_job
    observation_report["denied"] = {"raised": None}
except OperationFailed as exc:
    observation_report["denied"] = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": exc.error.category.value,
        "details": exc.error.details,
    }
await session.close()""",
)

_REPORT_PROGRAM = written_report_turn("observation_report")


@pytest.mark.anyio
async def test_a_shell_result_returns_whole_to_the_code_that_awaits_it(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = module_temp_root / "readiness-delivers-its-result" / "shell"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_START_PROGRAM, _READ_DELIVERED_PROGRAM, _REPORT_PROGRAM),
    ) as (client, _inference):
        run = await execute_agent_program(
            client, "deliver shell results once", permissions=_OWNED_CONTEXT_PERMISSIONS
        )
        report = await read_written_json_object(
            store_root,
            run.context_id,
            context="readiness delivery run output",
        )
        # Synchronous reads return their values to code.
        counterpart = report["counterpart"]
        assert isinstance(counterpart, dict)
        stdout = counterpart["stdout"]
        assert isinstance(stdout, str)
        assert len(stdout) > _LONG_OUTPUT_CHARACTERS // 2
        observed = report["observed"]
        assert isinstance(observed, dict)
        assert observed["status"] == "completed"
        observed_stdout = observed["stdout_tail"]
        assert isinstance(observed_stdout, str)
        assert 0 < len(observed_stdout) < len(stdout)
        assert observed_stdout.splitlines()[-40:] == stdout.splitlines()[-40:]
        output_lines = report["output_lines"]
        assert isinstance(output_lines, list) and len(output_lines) == 40
        invocations = report["invocations"]
        assert isinstance(invocations, list) and len(invocations) == 5
        assert all(
            isinstance(line, dict)
            and line["stream"] in {"stdout", "stderr"}
            and str(line["text"]) in str(counterpart[str(line["stream"])])
            for line in output_lines
        )
        last_invocation = invocations[-1]
        assert isinstance(last_invocation, dict)
        assert last_invocation["status"] == "succeeded"
        assert last_invocation["exit_code"] == 0
        assert last_invocation["command"] == ["bash", "-c", "sleep 0.5"]

        # A command read in a later CodeRun returns its whole value.
        assert report["long_value"] == counterpart

        # SHELL-BOUNDARY-IS-A-TYPED-FAILURE: awaiting the refused command raises
        # the typed refusal with process output. Stderr alone cannot invent a
        # canonical object or request.
        denied = report["denied"]
        assert isinstance(denied, dict)
        assert denied["raised"] == "ShellBoundaryDenied"
        assert denied["code"] == "shell_boundary_denied"
        assert denied["category"] == "policy"
        details = denied["details"]
        assert isinstance(details, dict)
        assert details["exit_code"] != 0
        assert details["permission_refusals"] == []
        state = await read_test_context_state(store_root, ContextId(run.context_id))
        assert not any(
            isinstance(message.content, InteractionRequestContent)
            and isinstance(message.content.request, ApprovalRequest)
            for message in state.communication.all_messages()
        )

        # A command that only exits non-zero returns its value.
        assert report["plain"] == {"exit_code": 3, "stdout": "", "stderr": ""}
