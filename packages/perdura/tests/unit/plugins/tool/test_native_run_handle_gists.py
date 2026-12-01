"""Context goal result rows retain compact gists while code reads the complete value."""

import json
from pathlib import Path

import pytest
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport, ToolReturned
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL


class _Process(SandboxProcessContext):
    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.reports.append(report)


class _Sandbox(SandboxCtxBus):
    def __init__(self, root: Path, result, *, history=None):
        self.result = result
        self.history = history
        process = _Process(
            patch={},
            workdir=str(root),
            context_id=ContextId("owner"),
            run_id=RunId("owner-run"),
            runtime_identity=derive_run_runtime_identity(
                ContextId("owner"), RunId("owner-run"), 1
            ),
        )
        process.reports = []
        process.begin_step_identity(
            step_id=StepId("owner-step"),
            step_index=StepSeq(0),
            first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
        )
        super().__init__(process)
        self.reports = process.reports
        self.calls = []

    async def sys_call(self, op, args=None):
        name = op
        arguments = args
        self.calls.append((name, arguments))
        if name == "operation.result.read":
            return {"kind": "succeeded", "result": {"value": self.result}}
        raise AssertionError(f"Unexpected syscall: {name}")


def _handle():
    return AgentHandle(
        context_id=ContextId("child"),
        operation_id=OperationId("created"),
    )


def _gists(sandbox):
    values = []
    for report in sandbox.reports:
        assert isinstance(report, ToolReturned)
        values.append(report.value)
    return values


@pytest.fixture(autouse=True)
def _tool_boundary():
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


async def test_a_large_child_result_row_states_its_shape_and_the_code_holds_it(
    tmp_path,
):
    answer = {
        "rows": [{"id": number, "note": "checked"} for number in range(60)],
        "total": 60,
    }
    sandbox = _Sandbox(tmp_path, answer)
    set_sandbox_ctx(sandbox)
    result = await _handle().result()
    assert result == answer
    (gist,) = _gists(sandbox)
    assert gist == {
        "type": "dict",
        "keys": list(answer),
        "chars": len(json.dumps(answer, ensure_ascii=False)),
    }
    assert gist == AgentHandle.result_gist(answer)


async def test_a_small_child_result_is_its_own_row(tmp_path):
    sandbox = _Sandbox(tmp_path, {"answer": 42})
    set_sandbox_ctx(sandbox)
    result = await _handle().result()
    assert _gists(sandbox) == [result] == [{"answer": 42}]


pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]
