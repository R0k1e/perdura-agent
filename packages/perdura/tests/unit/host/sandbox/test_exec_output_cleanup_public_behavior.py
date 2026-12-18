from __future__ import annotations

import json
import queue
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox import exec_cleanup
from perdura.infra.runtime.sandbox.exec_cleanup import (
    flush_pending_vfs_writes_or_emit_failure,
)
from perdura.infra.runtime.sandbox.exec_output import (
    PrintWriter,
    StepTextAccumulator,
    validate_artifacts,
    validate_inline,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.plugins.builtin.shell.driver import ShellSessionHandle
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL

HANDLE_CLASS_REGISTRY.register_class(ShellSessionHandle)


def test_step_text_accumulator_preserves_interleaved_stream_write_order() -> None:
    accumulator = StepTextAccumulator()
    stdout = PrintWriter(accumulator=accumulator)
    stderr = PrintWriter(accumulator=accumulator)

    assert stdout.write("") == 0
    assert stdout.write("first\n") == 6
    assert stderr.write("warning") == 7
    stderr.flush()
    assert stdout.write("tail") == 4
    stdout.flush()

    assert accumulator.text == "first\nwarningtail"


@given(
    operations=st.lists(
        st.tuples(
            st.booleans(),
            st.text(
                alphabet=st.characters(exclude_categories=("Cs",)),
                max_size=32,
            ),
            st.booleans(),
        ),
        max_size=80,
    )
)
def test_step_text_accumulator_preserves_arbitrary_unicode_stream_boundaries(
    operations: list[tuple[bool, str, bool]],
) -> None:
    accumulator = StepTextAccumulator()
    stdout = PrintWriter(accumulator=accumulator)
    stderr = PrintWriter(accumulator=accumulator)
    expected_parts: list[str] = []

    for use_stderr, text, flush in operations:
        writer = stderr if use_stderr else stdout
        assert writer.write(text) == len(text)
        expected_parts.append(text)
        if flush:
            writer.flush()

    expected = "".join(expected_parts)
    assert accumulator.finish() == expected
    assert accumulator.finish() == expected


def test_print_writer_never_emits_kernel_operations() -> None:
    write_queue: queue.SimpleQueue[list[bytes] | None] = queue.SimpleQueue()
    ctx = SandboxProcessContext(
        patch={},
        workdir="/tmp/work",
        write_queue=write_queue,
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        runtime_identity="runtime-1",
    )
    ctx.current_line = 7
    ctx.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    accumulator = StepTextAccumulator()
    writer = PrintWriter(accumulator=accumulator)

    for index in range(202):
        writer.write(f"{index}\n")
        writer.flush()

    assert write_queue.empty()
    assert accumulator.text == "".join(f"{index}\n" for index in range(202))


def test_step_text_accumulator_spool_preserves_recoverable_crash_text(
    tmp_path: Path,
) -> None:
    spool_path = tmp_path / "step-output.txt"
    accumulator = StepTextAccumulator(spool_path=spool_path)
    writer = PrintWriter(accumulator=accumulator)

    writer.write("before crash\n")
    writer.write("partial")

    assert spool_path.read_text(encoding="utf-8") == "before crash\npartial"
    assert accumulator.finish() == "before crash\npartial"
    assert accumulator.finish() == "before crash\npartial"


def test_artifact_and_inline_validation_public_contract(tmp_path: Path) -> None:
    artifact = tmp_path / "result.txt"
    artifact.write_text("result", encoding="utf-8")

    errors, resolved = validate_artifacts(
        {"_artifact": "result.txt", "value": 1}, str(tmp_path)
    )
    assert errors == []
    assert resolved["_artifact"] == [str(artifact)]

    many_errors, unchanged = validate_artifacts(
        {"_artifact": ["missing.txt", "../escape.txt"]}, str(tmp_path)
    )
    assert len(many_errors) == 2
    assert unchanged["_artifact"] == ["missing.txt", "../escape.txt"]

    type_errors, _ = validate_artifacts({"_artifact": 3}, str(tmp_path))
    assert type_errors == ["_artifact must be str or list[str], got int"]

    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        runtime_identity="runtime-1",
    )
    valid_errors, valid_payload = validate_inline(
        {"_artifact": "result.txt", "answer": 3},
        {"_return_contract": None},
        ctx,
    )
    assert valid_errors == []
    assert valid_payload["_artifact"] == [str(artifact)]

    schema_errors, _ = validate_inline(
        {"answer": "wrong"},
        {"_return_contract": int},
        ctx,
    )
    assert len(schema_errors) == 1
    assert "did not match its return contract" in schema_errors[0]


async def test_cleanup_failure_exec_result_preserves_collected_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages: queue.SimpleQueue[list[bytes]] = queue.SimpleQueue()
    context = SandboxProcessContext(
        patch={},
        workdir="/tmp/work",
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        runtime_identity="runtime-1",
        write_queue=messages,
        ipc_capability="test-capability",
    )
    context.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        first_operation_ordinal=2,
    )
    with context.tool_scope("mail.send", effect=None) as invocation:
        context.append_tool_call(
            invocation=invocation,
            args={},
            result=None,
            duration_ms=1,
            error=None,
        )

    async def _release_fails(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(exec_cleanup, "flush_pending_work_item_cancels", _release_fails)

    flushed = await flush_pending_vfs_writes_or_emit_failure(
        context,
        seq=1,
        ns={},
        max_var_value_len=1_024,
        failed_code="value = 1",
    )

    assert flushed is False
    [capability, payload] = messages.get_nowait()
    assert capability == b"test-capability"
    result = json.loads(payload)
    assert result["exit"] == "failure"
    [tool_call] = result["tool_calls"]
    assert tool_call["tool_name"] == "mail.send"
    assert tool_call["invocation_key"] == invocation.invocation_key
    assert tool_call["args"] == {}
    assert tool_call["result"] is None
    assert tool_call["error"] is None
