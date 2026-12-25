"""Real InfoTool and namespace provenance over the native Run source query.

Only IPC and admission-port transport are isolated. This does not claim a full
Host execution journey.
"""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    CodeCallPorts,
    loaded_code_operations,
    open_code_call_context,
)
from perdura.abi.execution.run_owned_operations import RunOperation
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.json import JsonObject
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.plugins.builtin.primitives.primitives import InfoTool
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import TypeAdapter

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")
_CREATED_STEP_ID = StepId("created:claimed")
_MODIFIED_STEP_ID = StepId("modified:claimed")
_JSON_OBJECT = TypeAdapter(JsonObject)


class _RealSyscallSandboxCtx:
    def __init__(
        self,
        namespace: TaskExecutionNamespace,
        context: CodeCallContext,
    ) -> None:
        self.namespace_ref = namespace
        self.tool_docs_snapshot: ToolDocsSnapshot | None = None
        self._context = context

    async def sys_call(self, op: str, args: dict[str, object] | None = None) -> object:
        if op != RunOperation.CANONICAL_CODE.value:
            raise AssertionError(f"Unexpected provenance syscall: {op!r}")
        arguments = _JSON_OBJECT.validate_python(args or {})
        call = await self._context.records_call(
            RunOperation.CANONICAL_CODE.value,
            arguments,
            phase=OperationPhase.EXECUTING,
        )
        dispatcher, _, configurations = loaded_code_operations(self._context)
        ports = CodeCallPorts(
            self._context.executor(call, services={"configurations": configurations})
        )
        result = await dispatcher.dispatch(ports.request, ports)
        return result.value


async def _recorded_code(root: Path, *codes: str) -> CodeCallContext:
    """A Context that ran and ended this code, as Steps `created` and `modified`."""

    context = await open_code_call_context(root)
    for name, code in zip(("created", "modified"), codes, strict=False):
        await context.held.ends(
            await context.held.runs(name, context.inference, code=code)
        )
    return context


def _namespace_with_function(
    *, signature_changed: bool
) -> tuple[SandboxProcessContext, TaskExecutionNamespace]:
    context = SandboxProcessContext(
        patch={
            "max_var_value_len": 400,
            "variable_memory_hard_limit_bytes": 20_000_000,
            "variable_memory_top_n": 5,
        },
        workdir="/tmp",
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        runtime_identity="provenance-test",
    )
    context.current_step_id = _CREATED_STEP_ID
    namespace = TaskExecutionNamespace(
        context,
        kernel_ns={"__builtins__": builtins},
    )
    context.namespace_ref = namespace

    def greet(name: str) -> str:
        """Greet someone by name."""
        return f"hi {name}"

    namespace["greet"] = greet
    namespace.observe_data_plane(
        step_id=_CREATED_STEP_ID,
        value_limit=400,
        hard_limit_bytes=20_000_000,
        top_n=5,
    )
    if signature_changed:
        context.current_step_id = _MODIFIED_STEP_ID

        def greet_v2(name: str, greeting: str = "hi") -> str:
            """Greet someone by name, with a configurable greeting."""
            return f"{greeting} {name}"

        namespace["greet"] = greet_v2
        namespace.observe_data_plane(
            step_id=_MODIFIED_STEP_ID,
            value_limit=400,
            hard_limit_bytes=20_000_000,
            top_n=5,
        )
    return context, namespace


@pytest.mark.anyio
async def test_info_reports_the_defining_step_and_its_source_when_unmodified(
    tmp_path: Path,
) -> None:
    _context, namespace = _namespace_with_function(signature_changed=False)
    recorded = await _recorded_code(tmp_path, "def greet(name): ...")
    ctx = _RealSyscallSandboxCtx(namespace, recorded)

    tool = InfoTool()
    tool.setup(ctx)
    rendered = await tool("greet")

    assert "hi" not in rendered or "Greet someone by name." in rendered
    assert "Defined at CodeRun created." in rendered
    assert "Source as of CodeRun created:" in rendered
    assert "def greet(name): ..." in rendered
    await recorded.held.close()


@pytest.mark.anyio
async def test_info_reports_both_steps_and_the_last_modified_source_when_redefined(
    tmp_path: Path,
) -> None:
    _context, namespace = _namespace_with_function(signature_changed=True)
    recorded = await _recorded_code(
        tmp_path, "def greet(name): ...", "def greet(name, greeting='hi'): ..."
    )
    ctx = _RealSyscallSandboxCtx(namespace, recorded)

    tool = InfoTool()
    tool.setup(ctx)
    rendered = await tool("greet")

    assert "Defined at CodeRun created." in rendered
    assert "Last modified at CodeRun modified." in rendered
    assert "Source as of CodeRun modified:" in rendered
    assert "def greet(name, greeting='hi'): ..." in rendered
    await recorded.held.close()


@pytest.mark.anyio
async def test_info_drives_same_name_function_correction_and_provenance_advance(
    tmp_path: Path,
) -> None:
    context, namespace = _namespace_with_function(signature_changed=False)

    def calculate_total(items: list[int]) -> int:
        """Calculate the total of integer items."""
        return len(items)

    namespace["calculate_total"] = calculate_total
    namespace.observe_data_plane(
        step_id=_CREATED_STEP_ID,
        value_limit=400,
        hard_limit_bytes=20_000_000,
        top_n=5,
    )
    recorded = await _recorded_code(
        tmp_path,
        "def calculate_total(items: list[int]) -> int:\n    return len(items)",
        "def calculate_total(items: list[int]) -> int:\n    return sum(items)",
    )
    ctx = _RealSyscallSandboxCtx(namespace, recorded)
    tool = InfoTool()
    tool.setup(ctx)

    before = await tool("calculate_total")
    current = namespace["calculate_total"]
    if not callable(current):
        raise AssertionError("calculate_total must remain callable")
    assert current([4, 7]) == 2
    assert "return len(items)" in before
    assert "Defined at CodeRun created." in before

    context.current_step_id = _MODIFIED_STEP_ID

    def calculate_total(items: list[int]) -> int:
        """Calculate the total of integer items."""
        return sum(items)

    namespace["calculate_total"] = calculate_total
    observation = namespace.observe_data_plane(
        step_id=_MODIFIED_STEP_ID,
        value_limit=400,
        hard_limit_bytes=20_000_000,
        top_n=5,
    )
    corrected = namespace["calculate_total"]
    if not callable(corrected):
        raise AssertionError("corrected calculate_total must remain callable")
    assert corrected([4, 7]) == 11

    function = next(
        item for item in observation.functions if item.public_path == "calculate_total"
    )
    assert function.created_step_id == _CREATED_STEP_ID
    assert function.last_modified_step_id == _MODIFIED_STEP_ID
    after = await tool("calculate_total")
    assert "return sum(items)" in after
    assert "Defined at CodeRun created." in after
    assert "Last modified at CodeRun modified." in after
    await recorded.held.close()
