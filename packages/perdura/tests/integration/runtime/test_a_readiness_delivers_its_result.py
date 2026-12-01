"""An asynchronous Handle's result reaches the Agent once, as its readiness.

A real Agent starts shell commands and parks. Its next Step receives unread
results through readiness, while synchronous reads and caught failures return
to code without duplicate mailbox records. The inline report retains those
values and typed failure details for comparison with the delivered readiness.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import (
    read_test_context_state,
    read_test_context_step_context,
    read_test_context_steps,
)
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
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.plugins.builtin.shell.driver import ShellInvocationHandle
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


# Step A starts four commands: one whose result it never reads, the same
# command read at once as the counterpart the readiness is compared with, one
# the sandbox refuses at a file boundary, and one that only exits non-zero. A
# short command read last keeps the Step open until the others have settled,
# so their readinesses are committed before the Step parks.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed shell readiness probes using yes/head, an outside write, exit and sleep; interpolation is the test-owned output argv, with no dependency installation.",
)
def _build_start_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Start shell commands and read only some of them.",
        f"""session = await shell.new_session()
long_job = await session.spawn({_LONG_COMMAND!r})
counterpart_job = await session.spawn({_LONG_COMMAND!r})
counterpart = await counterpart_job.get()
observed = await counterpart_job.observe()
output_lines = await counterpart_job.history(limit=40)
denied_job = await session.spawn(
    ["bash", "-c", "printf x > /etc/perdura-readiness-denied.txt"]
)
plain = await (await session.spawn(["bash", "-c", "exit 3"])).get()
await (await session.spawn(["bash", "-c", "sleep 0.5"])).get()
invocations = await session.history()
observation_report = {{
    "counterpart": counterpart,
    "observed": observed,
    "output_lines": output_lines,
    "invocations": invocations,
    "plain": plain,
    "long_operation_id": str(long_job.operation_id),
    "denied_operation_id": str(denied_job.operation_id),
}}
await suspend()""",
    )


_START_PROGRAM = _build_start_program()

# Step B reads both delivered results again: the value returns to code and
# the refusal raises with its recorded evidence. Neither repeats a mailbox row;
# a stderr-classified boundary failure cannot invent an approval request.
_READ_DELIVERED_PROGRAM = execute_python_turn(
    "Read the results the readinesses delivered.",
    """observation_report["long_value"] = await long_job.get()
try:
    await denied_job.get()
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

# The next Step reports the values the code retained, then returns.
_REPORT_PROGRAM = written_report_turn("observation_report")

# A readiness states this key only when it delivers its Handle's value, so its
# absence is how a readiness says no value is left to read.
_DELIVERED_VALUE_KEY = "result"


# The commands park the Run on their own readiness, so it needs no WorkItem.
_START_STEP = 0
_WOKEN_STEP = _START_STEP + 1
_AFTER_THE_READS = _START_STEP + 2


def _rows(items: object) -> tuple[JsonObject, ...]:
    assert isinstance(items, tuple)
    return tuple(
        {
            "name": str(item.message.meta.name),
            "data": item.message.data,
            "guide": list(item.message.guide),
        }
        for item in items
    )


def _readiness(rows: tuple[JsonObject, ...], operation_id: JsonValue) -> JsonObject:
    (row,) = [
        row
        for row in rows
        if row["name"] == "handle.ready"
        and isinstance(row["data"], dict)
        and row["data"]["operation_id"] == operation_id
    ]
    data = row["data"]
    assert isinstance(data, dict)
    return data


def _rows_of(rows: tuple[JsonObject, ...], tool: str) -> tuple[JsonObject, ...]:
    return tuple(
        data
        for row in rows
        if isinstance(data := row["data"], dict) and data.get("tool") == tool
    )


def _reads(rows: tuple[JsonObject, ...]) -> tuple[JsonObject, ...]:
    return _rows_of(rows, "ShellInvocationHandle.get")


@pytest.mark.anyio
async def test_a_shell_result_is_delivered_once_as_its_readiness(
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
        steps = await read_test_context_steps(store_root, run.context_id)
        woken = await read_test_context_step_context(
            store_root, run.context_id, steps[_WOKEN_STEP].step_id
        )
        after = await read_test_context_step_context(
            store_root, run.context_id, steps[_AFTER_THE_READS].step_id
        )
        report = await read_written_json_object(
            store_root,
            run.context_id,
            context="readiness delivery run output",
        )
        woken_rows = _rows(woken.mailbox_items)
        after_rows = _rows(after.mailbox_items)

        # F2: synchronous reads remain available in code without being reposted.
        counterpart = report["counterpart"]
        assert isinstance(counterpart, dict)
        stdout = counterpart["stdout"]
        assert isinstance(stdout, str)
        assert len(stdout) > _LONG_OUTPUT_CHARACTERS // 2
        assert _reads(woken_rows) == ()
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
        assert _rows_of(woken_rows, "ShellInvocationHandle.observe") == ()
        assert _rows_of(woken_rows, "ShellInvocationHandle.history") == ()
        assert _rows_of(woken_rows, "ShellSessionHandle.history") == ()

        # Readiness delivers the result gist; an explicit read retains the complete value.
        long_ready = _readiness(woken_rows, report["long_operation_id"])
        assert long_ready["result"] == ShellInvocationHandle.result_gist(counterpart)
        assert long_ready["call"] == "ShellSessionHandle.spawn"
        assert long_ready["step"] == _START_STEP

        # F2: neither successful nor failed synchronous reads are reposted.
        assert report["long_value"] == counterpart, (
            "a read after the delivery returns the whole value to the code"
        )
        after_reads = _reads(after_rows)
        assert after_reads == ()

        # SHELL-BOUNDARY-IS-A-TYPED-FAILURE: the refused command's readiness states
        # the failure and no value; get() raises the typed refusal with process
        # output. Stderr alone cannot invent a canonical object or request.
        denied_ready = _readiness(woken_rows, report["denied_operation_id"])
        assert denied_ready["status"] == "failed"
        assert _DELIVERED_VALUE_KEY not in denied_ready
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
            for message in state.communication.messages
        )

        # A command that only exits non-zero returns its value.
        assert report["plain"] == {"exit_code": 3, "stdout": "", "stderr": ""}
