"""Trace context behavior observed across the public Tool execution boundary."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Tracer
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.abi.execution.syscall import (
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallResult,
)
from perdura.infra.runtime.sandbox import process_ipc
from perdura.infra.telemetry.otel import inject_trace_context
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    RunId,
    StepId,
)


class _Process:
    """In-memory peer supplied to the public IPC message handler."""

    def __init__(self, *, handler=None, runtime_identity="runtime-1"):
        self._runtime_identity = runtime_identity
        self._context_id = ContextId("context-1")
        self._run_id = RunId("run-1")
        self._abandoned_waits = {}
        self._code_run_ends = {}
        self._code_run_submissions = {
            "step-1": SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("step-1"),
                ordinal=0,
            )
        }
        self._on_syscall = handler
        self._call_place = None

    async def project_syscall_reply(self, request, reply):
        return reply, ()


_TOOL_SPAN_NAME = "sandbox.syscall"


@pytest.fixture()
def span_recorder() -> Iterator[tuple[InMemorySpanExporter, Tracer]]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    with patch.object(trace, "get_tracer", return_value=tracer):
        yield exporter, tracer
    provider.shutdown()


def _tool_span(exporter: InMemorySpanExporter) -> ReadableSpan:
    return next(
        span for span in exporter.get_finished_spans() if span.name == _TOOL_SPAN_NAME
    )


async def _invoke_tool_call(
    monkeypatch: pytest.MonkeyPatch,
    *,
    trace_context: str | None,
) -> list[dict[str, object]]:
    sent: list[dict[str, object]] = []

    class _SyscallHandler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(
                    result=SyscallResult(value={"ok": True})
                ),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del step_id, deadline_at, writes

    async def capture(_process: object, message: dict[str, object]) -> None:
        sent.append(message)

    process = _Process(runtime_identity="task-1", handler=_SyscallHandler())
    monkeypatch.setattr(process_ipc, "send", capture)

    await process_ipc.handle_syscall(
        process,
        {
            "type": "syscall_request",
            "operation_id": "operation-1",
            "step_id": "step-1",
            "name": "memory.read_entry",
            "arguments": {"entry_id": "entry-1"},
            "trace_context": trace_context,
        },
    )
    return sent


@pytest.mark.anyio
async def test_incoming_run_trace_id_is_propagated_into_the_tool_span(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter, tracer = span_recorder
    with tracer.start_as_current_span("perdura.run") as run_span:
        run_trace_id = run_span.get_span_context().trace_id
        traceparent = inject_trace_context()

    assert traceparent is not None
    await _invoke_tool_call(monkeypatch, trace_context=traceparent)

    tool_span = _tool_span(exporter)
    assert tool_span.parent is not None
    assert tool_span.parent.trace_id == run_trace_id
    assert tool_span.get_span_context().trace_id == run_trace_id


@pytest.mark.anyio
async def test_absent_trace_context_creates_a_valid_root_tool_span(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter, _tracer = span_recorder

    await _invoke_tool_call(monkeypatch, trace_context=None)

    tool_span = _tool_span(exporter)
    assert tool_span.parent is None
    assert tool_span.get_span_context().trace_id != trace.INVALID_TRACE_ID
    assert tool_span.get_span_context().span_id != trace.INVALID_SPAN_ID


@pytest.mark.anyio
async def test_no_internal_routing_identifier_reaches_agent_visible_data(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exporter, tracer = span_recorder
    with tracer.start_as_current_span("perdura.run"):
        traceparent = inject_trace_context()

    sent = await _invoke_tool_call(monkeypatch, trace_context=traceparent)

    assert traceparent is not None
    assert sent == [
        {
            "type": "syscall_result",
            "operation_id": "operation-1",
            "outcome": {
                "kind": "succeeded",
                "result": {
                    "value": {"ok": True},
                    "committed_message_ids": [],
                },
            },
        }
    ]
