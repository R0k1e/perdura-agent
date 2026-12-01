"""Where a recorded tool call's source line comes from.

The line cursor is one mutable field advanced before every top-level statement.
An invocation that outlives the statement that issued it completes while the
cursor already names a later one. These assert the recorded line is the one that
issued the call, which is why it is snapshotted at scope entry.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.infra.runtime.sandbox.process_state import (
    SandboxProcessContext,
)
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL

from packages.perdura.tests.unit.infra.runtime.sandbox.test_exec_flow_handle_not_ready import (
    run_step,
)


def _started_context() -> SandboxProcessContext:
    context = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir="/sandbox",
    )
    context.begin_step_identity(
        step_id=StepId("step-source-line"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    return context


def _recorded_calls(result: dict[str, object]):
    return result["tool_calls"]


def _only_recorded_call(result: dict[str, object]):
    calls = _recorded_calls(result)
    assert len(calls) == 1
    return calls[0]


def _record(
    context: SandboxProcessContext,
    invocation,
    *,
    duration_ms: float = 1.0,
) -> None:
    context.append_tool_call(
        invocation=invocation,
        args={},
        result=None,
        duration_ms=duration_ms,
        error=None,
    )


@pytest.mark.anyio
async def test_recorded_line_is_the_statement_that_issued_the_call(
    tmp_path: Path,
) -> None:
    context = _started_context()

    def record():
        with context.tool_scope("probe.increment", None) as invocation:
            _record(context, invocation)

    result, _ = await run_step(
        tmp_path, "\n" * 6 + "record()", {"record": record}, context=context
    )
    assert _only_recorded_call(result)["source_line"] == 7


@pytest.mark.anyio
async def test_a_later_statement_does_not_relabel_a_call_already_in_flight(
    tmp_path: Path,
) -> None:
    context = _started_context()

    def record():
        with context.tool_scope("probe.increment", None) as invocation:
            context.current_line = 42
            _record(context, invocation)

    result, _ = await run_step(
        tmp_path, "\n" * 6 + "record()", {"record": record}, context=context
    )
    assert _only_recorded_call(result)["source_line"] == 7


@pytest.mark.anyio
async def test_overlapping_invocations_keep_their_own_lines(tmp_path: Path) -> None:
    context = _started_context()

    def record():
        with context.tool_scope("probe.slow", None) as slow:
            context.current_line = 4
            with context.tool_scope("probe.fast", None) as fast:
                _record(context, fast, duration_ms=1.0)
            _record(context, slow, duration_ms=2.0)

    result, _ = await run_step(
        tmp_path, "\n\nrecord()", {"record": record}, context=context
    )
    assert {
        call["tool_name"]: call["source_line"] for call in _recorded_calls(result)
    } == {"probe.fast": 4, "probe.slow": 3}


@pytest.mark.anyio
async def test_a_step_with_no_tracked_statement_records_no_line(tmp_path: Path) -> None:
    context = _started_context()

    def record():
        context.current_line = 0
        with context.tool_scope("probe.increment", None) as invocation:
            _record(context, invocation)

    result, _ = await run_step(
        tmp_path, "record()", {"record": record}, context=context
    )
    assert _only_recorded_call(result)["source_line"] is None
