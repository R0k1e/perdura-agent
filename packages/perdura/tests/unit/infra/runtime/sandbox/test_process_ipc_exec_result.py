from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Generator
from types import SimpleNamespace

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.app.step_failure_view import dashboard_step_error
from perdura.infra.runtime.execution.sandbox_step_adapter import (
    SandboxContinueOutcome,
    SandboxFailedOutcome,
    SandboxFinishOutcome,
    SandboxWaitOutcome,
)
from perdura.infra.runtime.sandbox import process_ipc
from perdura.infra.runtime.sandbox.blob_store import (
    BlobPurpose,
    SharedBlobStore,
    write_python_value_shm,
)
from perdura.infra.runtime.sandbox.process_ipc import (
    deserialize_result,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
)
from perdura.kernel.execution.public_value_projection import (
    PythonValueProjectionMode,
    PythonValuePublicProjection,
)
from perdura.kernel.execution.sandbox_errors import SandboxCrashError
from perdura.primitive.identities import ContextId, RunId


class _Process:
    def __init__(self) -> None:
        self._namespace_ipc_store = SharedBlobStore()
        self._runtime_identity = "runtime-1"
        self._context_id = ContextId("context-1")
        self._run_id = RunId("run-1")
        self._exec_trace_context = None
        self._exec_canonical_code: str | None = None
        self._exec_deadline_at: float | None = None
        self._exec_submission = None
        self._closing = False
        self._syscall_tasks: set[asyncio.Task[None]] = set()
        self._execution_sequence_tasks: dict[int, asyncio.Task[None]] = {}
        self._pending_exec = asyncio.get_running_loop().create_future()
        self._on_syscall = None
        self._pending_operation_ids: set[str] = set()
        self._abandoned_waits = {}
        self._code_run_submissions: dict[str, object] = {}
        self.kill_reasons: list[str | None] = []

    def kill_process(self, *, reason: str | None = None) -> None:
        self.kill_reasons.append(reason)


def _process_holding_finish_payload() -> tuple[_Process, str]:
    """A process whose sandbox has announced one finish-payload segment."""
    process = _Process()
    process._namespace_ipc_store.prepare()
    uid = write_python_value_shm(
        {"answer": 42}, namespace=process._namespace_ipc_store.namespace
    )
    process._namespace_ipc_store.track(
        uid,
        runtime_identity=process._runtime_identity,
        purpose=BlobPurpose.FINISH_PAYLOAD,
    )
    return process, uid


async def _unused_result(_process: object, _message: object) -> object:
    return object()


@pytest.mark.asyncio
async def test_exec_result_waits_for_each_earlier_execution_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    syscall_started = asyncio.Event()
    release_syscall = asyncio.Event()
    expected_result = object()

    async def blocked_syscall(
        _process: object, _message: object, *, submission: object
    ) -> None:
        assert submission is None
        syscall_started.set()
        await release_syscall.wait()

    async def result(_process: object, _message: object) -> object:
        return expected_result

    process = _Process()
    process._closing = False
    process._syscall_tasks = set()
    process._execution_sequence_tasks = {}
    process._pending_exec = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(process_ipc, "handle_syscall", blocked_syscall)
    monkeypatch.setattr(process_ipc, "deserialize_result", result)

    process_ipc.dispatch_message(
        process,
        {"type": "syscall_request", "execution_sequence": 1},
    )
    await syscall_started.wait()
    process_ipc.dispatch_message(
        process,
        {"type": "exec_result", "execution_sequence": 2},
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert not process._pending_exec.done()
    release_syscall.set()
    assert await process._pending_exec is expected_result


@pytest.mark.asyncio
async def test_exec_result_settles_when_an_earlier_execution_task_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failed_syscall(
        _process: object, _message: object, *, submission: object
    ) -> None:
        assert submission is None
        raise RuntimeError("confirm delivery failed")

    process = _Process()
    process._closing = False
    process._syscall_tasks = set()
    process._execution_sequence_tasks = {}
    process._pending_exec = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(process_ipc, "handle_syscall", failed_syscall)
    monkeypatch.setattr(
        process_ipc,
        "deserialize_result",
        _unused_result,
    )

    process_ipc.dispatch_message(
        process,
        {
            "type": "syscall_request",
            "operation_id": "operation-confirm",
            "execution_sequence": 1,
        },
    )
    process_ipc.dispatch_message(
        process,
        {"type": "exec_result", "execution_sequence": 2},
    )

    with pytest.raises(SandboxCrashError, match="result_sequence=2") as error:
        await asyncio.wait_for(
            process._pending_exec, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
    assert "preceding_sequences=(1,)" in str(error.value)
    assert "operation_id='operation-confirm'" in str(error.value)
    assert process.kill_reasons == ["exec_result_preceding_execution"]


@pytest.mark.asyncio
async def test_exec_result_wait_for_preceding_task_is_bounded_by_step_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    waiting_for_preceding = asyncio.Event()
    timer: asyncio.Timeout | None = None

    async def stalled_syscall(
        _process: object, _message: object, *, submission: object
    ) -> None:
        assert submission is None
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def controlled_wait_for(
        pending: Awaitable[object], *, timeout: float
    ) -> object:
        nonlocal timer
        assert timeout == 30.0
        async with asyncio.timeout(timeout) as scope:
            timer = scope
            waiting_for_preceding.set()
            return await pending

    process = _Process()
    process._closing = False
    process._syscall_tasks = set()
    process._execution_sequence_tasks = {}
    process._pending_exec = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(process_ipc, "handle_syscall", stalled_syscall)
    monkeypatch.setattr(process_ipc, "deserialize_result", _unused_result)
    monkeypatch.setattr(
        process_ipc, "time", SimpleNamespace(**{**vars(time), "time": lambda: 100.0})
    )
    monkeypatch.setattr(
        process_ipc,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "wait_for": controlled_wait_for}),
    )

    process_ipc.dispatch_message(
        process,
        {"type": "syscall_request", "execution_sequence": 1},
    )
    await started.wait()
    process._exec_deadline_at = 130.0
    process_ipc.dispatch_message(
        process,
        {"type": "exec_result", "execution_sequence": 2},
    )
    await waiting_for_preceding.wait()
    assert not process._pending_exec.done()
    assert timer is not None
    timer.reschedule(asyncio.get_running_loop().time())

    with pytest.raises(SandboxCrashError, match="deadline"):
        await asyncio.wait_for(
            process._pending_exec, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
    assert cancelled.is_set()
    assert process.kill_reasons == ["exec_result_preceding_execution_deadline"]
    await asyncio.gather(*process._syscall_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_reply_send_failure_reaches_exec_result_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(
                    result=SyscallResult(value={"ok": True})
                ),
            )

    async def send(
        _process: object,
        _message: dict[str, object],
        *,
        deadline: LocalDeadline,
    ) -> None:
        raise RuntimeError("syscall reply could not be sent")

    async def project_reply(
        _request: SandboxSyscallRequest, reply: SandboxSyscallReply
    ) -> SandboxSyscallReply:
        return reply

    process = _Process()
    process._closing = False
    process._syscall_tasks = set()
    process._execution_sequence_tasks = {}
    process._pending_exec = asyncio.get_running_loop().create_future()
    process._on_syscall = Handler()
    process._pending_operation_ids = set()
    process._abandoned_waits = {}
    process.project_syscall_reply = project_reply
    monkeypatch.setattr(process_ipc, "send", send)
    monkeypatch.setattr(
        process_ipc,
        "deserialize_result",
        _unused_result,
    )

    process_ipc.dispatch_message(
        process,
        {
            "type": "syscall_request",
            "operation_id": "operation-confirm",
            "step_id": "step-1",
            "deadline_at": time.time() + 1,
            "name": "tool.answer",
            "arguments": {},
            "trace_context": None,
            "execution_sequence": 1,
        },
    )
    process_ipc.dispatch_message(
        process,
        {"type": "exec_result", "execution_sequence": 2},
    )

    with pytest.raises(SandboxCrashError, match="operation-confirm"):
        await asyncio.wait_for(
            process._pending_exec, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
    assert process.kill_reasons == ["exec_result_preceding_execution"]


@pytest.mark.asyncio
async def test_an_uncertain_reply_leaves_exec_result_settlement_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallOutcomeUnknown(
                    error=SyscallError(
                        category=SyscallErrorCategory.TIMEOUT,
                        code=SyscallErrorCode("deadline_expired_after_dispatch"),
                        developer=DeveloperDiagnostic(
                            summary=("operation deadline expired after effect dispatch")
                        ),
                        agent_sentence="operation deadline expired after effect dispatch",
                        details={},
                    )
                ),
            )

    async def send(
        _process: object,
        _message: dict[str, object],
        *,
        deadline: LocalDeadline,
    ) -> None:
        del deadline

    async def project_reply(
        _request: SandboxSyscallRequest, reply: SandboxSyscallReply
    ) -> SandboxSyscallReply:
        return reply

    process = _Process()
    process._closing = False
    process._syscall_tasks = set()
    process._execution_sequence_tasks = {}
    process._pending_exec = asyncio.get_running_loop().create_future()
    process._on_syscall = Handler()
    process._pending_operation_ids = set()
    process._abandoned_waits = {}
    process.project_syscall_reply = project_reply
    monkeypatch.setattr(process_ipc, "send", send)
    monkeypatch.setattr(
        process_ipc,
        "deserialize_result",
        _unused_result,
    )

    process_ipc.dispatch_message(
        process,
        {
            "type": "syscall_request",
            "operation_id": "operation-unsettled",
            "step_id": "step-1",
            "deadline_at": time.time() + 1,
            "name": "tool.answer",
            "arguments": {},
            "trace_context": None,
            "execution_sequence": 1,
        },
    )
    process_ipc.dispatch_message(
        process,
        {"type": "exec_result", "execution_sequence": 2},
    )

    await asyncio.wait_for(
        process._pending_exec, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    assert process.kill_reasons == []


def _tool_call(
    *,
    invocation_key: str,
    tool_name: str,
    error: str | None = None,
    method_name: str | None = None,
    source_line: int | None = None,
) -> dict[str, object]:
    contract = {
        "return_kind": "value",
        "result_emission": "emit",
        "handle_type": "",
    }
    if method_name is not None:
        contract["method_name"] = method_name
    return {
        "tool_name": tool_name,
        "invocation_key": invocation_key,
        "parent_invocation_key": None,
        "source_line": source_line,
        "args": {
            "args": [],
            "kwargs": {},
            "contract": contract,
        },
        "result": {"ok": error is None},
        "duration_ms": 1.5,
        "error": error,
    }


@pytest.mark.asyncio
async def test_normal_exec_result_preserves_every_tool_call() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "text_output": "stdout\nstderr\n",
            "tool_calls": [
                _tool_call(
                    invocation_key="step-1:2",
                    tool_name="state.save",
                ),
                _tool_call(
                    invocation_key="step-1:3",
                    tool_name="web.read",
                ),
                _tool_call(
                    invocation_key="step-1:4",
                    tool_name="mail.send",
                    error="delivery failed",
                ),
            ],
        },
    )

    assert isinstance(outcome, SandboxContinueOutcome)
    assert outcome.text_output == "stdout\nstderr\n"
    assert tuple(call.tool_name for call in outcome.tool_calls) == (
        "state.save",
        "web.read",
        "mail.send",
    )
    assert outcome.tool_calls[0].invocation_key == "step-1:2"
    assert outcome.tool_calls[2].error == "delivery failed"


@pytest.mark.asyncio
async def test_a_recorded_tool_call_keeps_the_source_line_the_sandbox_reported() -> (
    None
):
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "tool_calls": [
                _tool_call(
                    invocation_key="step-line:2",
                    tool_name="browser.goto",
                    source_line=3,
                ),
                _tool_call(
                    invocation_key="step-line:3",
                    tool_name="browser.text",
                ),
            ],
        },
    )

    assert isinstance(outcome, SandboxContinueOutcome)
    assert outcome.tool_calls[0].source_line == 3
    assert outcome.tool_calls[1].source_line is None


@pytest.mark.asyncio
async def test_a_tool_call_source_line_is_absent_rather_than_zero() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "tool_calls": [
                _tool_call(
                    invocation_key="step-line:4",
                    tool_name="browser.goto",
                    source_line=0,
                )
            ],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert "source_line" in outcome.step_error.developer.summary


@pytest.mark.asyncio
async def test_handle_method_contract_projects_tool_call() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "tool_calls": [
                _tool_call(
                    invocation_key="step-handle:2",
                    tool_name="event_source.unsubscribe",
                    method_name="unsubscribe",
                )
            ],
        },
    )

    assert isinstance(outcome, SandboxContinueOutcome)
    assert outcome.tool_calls[0].invocation_key == "step-handle:2"
    assert outcome.tool_calls[0].tool_name == "event_source.unsubscribe"


@pytest.mark.asyncio
async def test_failure_preserves_tool_call_recorded_before_code_failed() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "text_output": "before failure\n",
            "reason": "Line 2: raise RuntimeError('boom')",
            "failed_line": 2,
            "tool_calls": [
                _tool_call(
                    invocation_key="step-2:2",
                    tool_name="mail.send",
                )
            ],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.text_output == "before failure\n"


@pytest.mark.asyncio
async def test_task_failure_flag_survives_the_sandbox_ipc_boundary() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "stop this Task",
            "run_failure": True,
            "tool_calls": [],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.run_failure is True
    assert outcome.step_error.developer.summary == "stop this Task"
    assert outcome.step_error.location == "agent_code"
    assert outcome.tool_calls == ()
    # No tool call is attributed to the failing line here, so REJECTION-
    # CONTRACT-001/002 have no identity to resolve: an ordinary Python bug,
    # not a Tool/Handle-method invocation, is the common `None` case.
    assert outcome.step_error.invoked_name is None


@pytest.mark.asyncio
async def test_failure_names_the_tool_call_attributed_to_the_failing_line() -> None:
    """REJECTION-CONTRACT-001/002's identity source."""
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "TypeError: unexpected keyword argument 'seconds'",
            "failed_line": 3,
            "tool_calls": [
                _tool_call(
                    invocation_key="step-3:2",
                    tool_name="events.source.timer.after",
                    error="TypeError: unexpected keyword argument 'seconds'",
                    source_line=3,
                )
            ],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.invoked_name == "events.source.timer.after"


@pytest.mark.asyncio
async def test_failure_carries_the_reference_set_of_the_steps_own_code() -> None:
    """REJECTION-CONTRACT-004's reference set is derived where the code is.

    The host retained this Step's canonical code when it dispatched the exec,
    so the walk runs here rather than asking the guide layer to reach across
    to the Message that carries the code. A dynamically assembled call and a
    subscript target are out of the clause's scope and contribute nothing.
    """
    process = _Process()
    process._exec_canonical_code = (
        "workspace.plugins.dev.pack(path='p')\n"
        "getattr(plugin, 'install')(src='x')\n"
        "handlers['new']()\n"
        "work.create(done_when=['x'])\n"
        "workspace.plugins.dev.pack(path='q')\n"
    )

    outcome = await deserialize_result(
        process,
        {
            "exit": "failure",
            "reason": "TypeError: unexpected keyword argument 'path'",
            "failed_line": 1,
            "tool_calls": [
                _tool_call(
                    invocation_key="step-1:1",
                    tool_name="workspace.plugins.dev.pack",
                    error="TypeError: unexpected keyword argument 'path'",
                    source_line=1,
                )
            ],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.referenced_call_targets == (
        "workspace.plugins.dev.pack",
        "work.create",
    )


@pytest.mark.asyncio
async def test_failure_carries_no_reference_set_without_retained_step_code() -> None:
    """A failure raised before any code was dispatched names no references."""
    outcome = await deserialize_result(
        _Process(),
        {"exit": "failure", "reason": "boom", "failed_line": 2},
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.referenced_call_targets == ()


@pytest.mark.asyncio
async def test_failure_prefers_the_failed_call_at_a_shared_line() -> None:
    """Two calls attributed to the same line (a nested expression) resolve to
    the one this Step's own record marks failed, not the first by position."""
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "boom",
            "failed_line": 5,
            "tool_calls": [
                _tool_call(
                    invocation_key="step-5:2",
                    tool_name="state.save",
                    source_line=5,
                ),
                _tool_call(
                    invocation_key="step-5:3",
                    tool_name="mail.send",
                    error="boom",
                    source_line=5,
                ),
            ],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.invoked_name == "mail.send"


@pytest.mark.asyncio
async def test_failure_names_nothing_when_two_calls_at_the_line_both_failed() -> None:
    """Ambiguous attribution never guesses; REJECTION-CONTRACT-003's "no
    fuzzy matching" discipline applies to identity resolution too."""
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "boom",
            "failed_line": 5,
            "tool_calls": [
                _tool_call(
                    invocation_key="step-5:2",
                    tool_name="state.save",
                    error="boom",
                    source_line=5,
                ),
                _tool_call(
                    invocation_key="step-5:3",
                    tool_name="mail.send",
                    error="boom",
                    source_line=5,
                ),
            ],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.invoked_name is None


@pytest.mark.asyncio
async def test_finish_and_suspend_preserve_tool_calls() -> None:
    finishing, payload_uid = _process_holding_finish_payload()
    tool_calls = [
        _tool_call(
            invocation_key="step-3:2",
            tool_name="state.save",
        )
    ]

    finish = await deserialize_result(
        finishing,
        {
            "exit": "finish",
            "payload_shm_uid": payload_uid,
            "tool_calls": tool_calls,
        },
    )
    suspend = await deserialize_result(
        _Process(),
        {"exit": "suspend", "guidance": "wait", "tool_calls": tool_calls},
    )

    assert isinstance(finish, SandboxFinishOutcome)
    assert isinstance(suspend, SandboxWaitOutcome)
    assert finish.tool_calls == suspend.tool_calls
    assert finish.tool_calls[0].invocation_key == "step-3:2"


@pytest.mark.asyncio
async def test_finish_carries_the_excerpt_the_sandbox_took_of_the_return_value() -> (
    None
):
    excerpting, excerpted_uid = _process_holding_finish_payload()
    unexcerpting, unexcerpted_uid = _process_holding_finish_payload()

    excerpted = await deserialize_result(
        excerpting,
        {
            "exit": "finish",
            "payload_shm_uid": excerpted_uid,
            "tool_calls": [],
            "return_value_excerpt": "[{'site': 'a', 'price': 119}]",
        },
    )
    unexcerpted = await deserialize_result(
        unexcerpting,
        {"exit": "finish", "payload_shm_uid": unexcerpted_uid, "tool_calls": []},
    )

    assert isinstance(excerpted, SandboxFinishOutcome)
    assert isinstance(unexcerpted, SandboxFinishOutcome)
    assert excerpted.value_excerpt == "[{'site': 'a', 'price': 119}]"
    assert unexcerpted.value_excerpt is None


@pytest.mark.asyncio
async def test_finish_carries_the_public_return_projection() -> None:
    finishing, payload_uid = _process_holding_finish_payload()
    projection = {
        "value": "/tmp_workspace/results/digest.md",
        "mode": "json",
    }
    outcome = await deserialize_result(
        finishing,
        {
            "exit": "finish",
            "payload_shm_uid": payload_uid,
            "tool_calls": [],
            "return_value_projection": projection,
        },
    )

    assert isinstance(outcome, SandboxFinishOutcome)
    assert outcome.public_projection == PythonValuePublicProjection(
        value="/tmp_workspace/results/digest.md",
        mode=PythonValueProjectionMode.JSON,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_calls",
    [
        None,
        [{}],
        [
            {
                **_tool_call(
                    invocation_key="step-4:2",
                    tool_name="mail.send",
                ),
                "args": {"contract": {"return_kind": "value"}},
            }
        ],
        [
            {
                **_tool_call(
                    invocation_key="step-4:2",
                    tool_name="mail.send",
                ),
                "unexpected": "forged",
            }
        ],
        [
            {
                **_tool_call(
                    invocation_key="step-4:2",
                    tool_name="mail.send",
                ),
                "duration_ms": True,
            }
        ],
        [
            _tool_call(
                invocation_key="step-4:2",
                tool_name="mail.send",
            ),
            _tool_call(
                invocation_key="step-4:2",
                tool_name="state.save",
            ),
        ],
    ],
)
async def test_malformed_tool_calls_fail_closed(tool_calls: object) -> None:
    outcome = await deserialize_result(
        _Process(),
        {"exit": "normal", "tool_calls": tool_calls},
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.tool_calls == ()


@pytest.fixture()
def recorded_tool_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_ipc.observability_otel.get_tracer",
        lambda: tracer,
    )
    yield exporter
    provider.shutdown()


def _tool_spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    return [
        span
        for span in exporter.get_finished_spans()
        if span.name == "sandbox.tool_call"
    ]


@pytest.mark.asyncio
async def test_every_visible_tool_call_is_observable_including_failures(
    recorded_tool_spans: InMemorySpanExporter,
) -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "tool_calls": [
                _tool_call(
                    invocation_key="call-ok",
                    tool_name="web.request",
                ),
                _tool_call(
                    invocation_key="call-bad",
                    tool_name="shell.spawn",
                    error="RuntimeError('boom')",
                ),
                _tool_call(
                    invocation_key="call-idempotent",
                    tool_name="fs.read",
                ),
            ],
        },
    )

    spans = _tool_spans(recorded_tool_spans)
    assert [span.attributes["tool.name"] for span in spans] == [
        "web.request",
        "shell.spawn",
        "fs.read",
    ]
    failed = next(
        span for span in spans if span.attributes["tool.name"] == "shell.spawn"
    )
    assert failed.status.status_code is StatusCode.ERROR
    assert failed.status.description == "RuntimeError('boom')"

    assert isinstance(outcome, SandboxContinueOutcome)
    assert [call.invocation_key for call in outcome.tool_calls] == [
        "call-ok",
        "call-bad",
        "call-idempotent",
    ]


@pytest.mark.asyncio
async def test_tool_call_span_carries_the_sandbox_measured_duration(
    recorded_tool_spans: InMemorySpanExporter,
) -> None:
    call = _tool_call(
        invocation_key="call-timed",
        tool_name="web.request",
    )
    call["duration_ms"] = 250.0

    await deserialize_result(
        _Process(),
        {"exit": "normal", "tool_calls": [call]},
    )

    span = _tool_spans(recorded_tool_spans)[0]
    assert span.end_time is not None and span.start_time is not None
    assert span.end_time - span.start_time == 250_000_000


@pytest.mark.asyncio
async def test_no_tool_calls_produce_no_spans(
    recorded_tool_spans: InMemorySpanExporter,
) -> None:
    await deserialize_result(_Process(), {"exit": "normal", "tool_calls": []})

    assert _tool_spans(recorded_tool_spans) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource_usage",
    [
        None,
        {},
        {"user_cpu_ms": 12.0, "system_cpu_ms": 3.0, "max_rss_kb": 90112.0},
        {"user_cpu_ms": "not-a-number"},
        {"unexpected": 1},
        "not-an-object",
        [1, 2, 3],
    ],
)
async def test_resource_usage_never_changes_the_step_outcome(
    resource_usage: object,
) -> None:
    tool_calls = [
        _tool_call(
            invocation_key="step-9:2",
            tool_name="state.save",
        )
    ]
    baseline = await deserialize_result(
        _Process(),
        {"exit": "normal", "tool_calls": tool_calls},
    )
    observed = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "tool_calls": tool_calls,
            "resource_usage": resource_usage,
        },
    )

    assert isinstance(observed, SandboxContinueOutcome)
    assert observed.tool_calls == baseline.tool_calls
    assert observed.output == baseline.output


@pytest.mark.asyncio
async def test_well_formed_resource_usage_reaches_the_outcome() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "tool_calls": [],
            "resource_usage": {
                "user_cpu_ms": 12.5,
                "system_cpu_ms": 3.25,
                "max_rss_kb": 90112.0,
            },
        },
    )

    assert isinstance(outcome, SandboxContinueOutcome)
    assert outcome.resource_usage is not None
    assert outcome.resource_usage.user_cpu_ms == 12.5
    assert outcome.resource_usage.max_rss_kb == 90112.0


@pytest.mark.asyncio
async def test_failed_step_still_reports_its_resource_usage() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Line 2: raise RuntimeError('boom')",
            "failed_line": 2,
            "tool_calls": [],
            "resource_usage": {"user_cpu_ms": 40.0},
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.resource_usage is not None
    assert outcome.resource_usage.user_cpu_ms == 40.0


@pytest.mark.asyncio
async def test_the_workdir_delta_crosses_the_exec_result_seam() -> None:
    """The receipt's second source rides the seam its siblings already use.

    One field beside `file_writes`/`file_reads`, validated the same way and on
    the same message, rather than a second channel or a round trip inside the
    Step.
    """

    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "text_output": "",
            "tool_calls": [],
            "workdir_delta": {
                "root": "/jobs/job-1/tasks/task-1/workdir",
                "available": True,
                "truncated": True,
                "changes": [
                    {
                        "relative_path": "out/copied.bin",
                        "kind": "file_added",
                        "size_bytes": 4096,
                    }
                ],
            },
        },
    )

    assert isinstance(outcome, SandboxContinueOutcome)
    delta = outcome.workdir_delta
    assert delta.available is True
    assert delta.truncated is True
    assert delta.root == "/jobs/job-1/tasks/task-1/workdir"
    (change,) = delta.changes
    assert change.relative_path == "out/copied.bin"
    assert change.size_bytes == 4096


@pytest.mark.asyncio
async def test_an_exec_result_without_a_workdir_delta_reports_no_snapshot_side() -> (
    None
):
    """A peer that says nothing about the workdir has no snapshot to compare.

    The field is additive to the wire shape, so its absence reads as "this
    Step has no traversal side" -- which the receipt then states -- rather
    than as a malformed message.
    """

    outcome = await deserialize_result(
        _Process(),
        {"exit": "normal", "text_output": "", "tool_calls": []},
    )

    assert isinstance(outcome, SandboxContinueOutcome)
    assert outcome.workdir_delta.available is False
    assert outcome.workdir_delta.changes == ()


@pytest.mark.asyncio
async def test_a_malformed_workdir_delta_fails_the_step_closed() -> None:
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "normal",
            "text_output": "",
            "tool_calls": [],
            "workdir_delta": ["not", "an", "object"],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.workdir_delta.available is False


@pytest.mark.asyncio
async def test_a_return_that_was_not_taken_crosses_as_an_expected_failure_at_its_line() -> (
    None
):
    """The sandbox ran the block and reports the failure at the return it could not take.

    The sentence arrives in the field every expected failure uses; the developer
    `summary` is value-free so a repeat with a different value keeps one
    signature; and the call on the return line is not blamed, because it
    succeeded.
    """
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Return not taken at line 4: the block holding this return also did other work.",
            "failed_line": 4,
            "tool_calls": [
                _tool_call(
                    invocation_key="step-1:2",
                    tool_name="web.request",
                    source_line=4,
                )
            ],
            "return_not_taken": {
                "reason": "produced_value",
                "constructs": [{"kind": "call", "name": "web.request"}],
            },
            "failure_sentence": "Return not taken at line 4: this block also did other work.",
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    error = outcome.step_error
    assert error.category is ErrorCategory.EXECUTION_FAILED
    assert error.location == "agent_code:4"
    assert error.expected is True
    assert error.stated_by_tool_result is False
    assert error.boundary_refusal is None
    assert error.invoked_name is None
    assert error.referenced_call_targets == ()
    assert error.agent_sentence == (
        "Return not taken at line 4: this block also did other work."
    )
    assert error.developer.summary == (
        "Return not taken at line 4: the block holding this return also did other work."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed",
    [
        True,
        {"reason": "no_such_reason"},
        {"reason": "produced_value"},
        {"reason": "unread_output", "constructs": [{"kind": "call", "name": "len"}]},
        {"reason": "name_from_this_step", "constructs": [{"kind": "name"}]},
    ],
)
async def test_a_not_taken_cause_the_host_cannot_read_is_a_protocol_failure(
    malformed: object,
) -> None:
    """The cause is validated where it crosses: a reason with constructs that are not its own is refused."""
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Return not taken at line 4: the returned value was not held before this Step.",
            "failed_line": 4,
            "return_not_taken": malformed,
            "failure_sentence": "Return not taken at line 4.",
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.location == "sandbox_exec_result"
    assert outcome.step_error.expected is False


@pytest.mark.asyncio
async def test_the_call_on_a_failing_line_is_blamed_unless_the_return_was_not_taken() -> (
    None
):
    """The attribution the not-taken failure withholds is real for every other failure."""
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "RuntimeError: boom",
            "failed_line": 4,
            "tool_calls": [
                _tool_call(
                    invocation_key="step-1:2",
                    tool_name="web.request",
                    source_line=4,
                )
            ],
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.invoked_name == "web.request"


@pytest.mark.asyncio
async def test_an_ordinary_failure_carries_no_boundary_refusal() -> None:
    """The refusal arm is entered by the typed field, never by the reason text."""
    outcome = await deserialize_result(
        _Process(),
        {"exit": "failure", "reason": "RuntimeError: boom", "failed_line": 2},
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    assert outcome.step_error.category is ErrorCategory.EXECUTION_FAILED
    assert outcome.step_error.boundary_refusal is None
    # A producer that has not migrated to a real sentence yet defaults to its
    # own summary (mirrors SyscallError.agent_sentence's default).
    assert outcome.step_error.agent_sentence == outcome.step_error.developer.summary


@pytest.mark.asyncio
async def test_an_uncaught_argument_binding_error_crosses_as_input_validation() -> None:
    """MBX-014: the sandbox's own ToolArgumentBindingError is a validation refusal.

    `validation_tool`/`validation_signature` are set only by
    ``exec_flow._emit_failure_result`` for an uncaught
    ``ToolArgumentBindingError``; their presence -- not any parsing of
    ``reason`` -- is what selects ``ErrorCategory.INPUT_VALIDATION`` here.
    """
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": (
                "Line 3: await work.list(bogus=True)\n"
                "work.list: it takes no argument bogus; nothing ran. "
                "See man('work.list')."
            ),
            "failure_sentence": (
                "work.list: it takes no argument bogus; nothing ran. "
                "See man('work.list')."
            ),
            "failed_line": 3,
            "tool_calls": [],
            "validation_tool": "work.list",
            "validation_signature": (
                "await work.list(*, phase: str | None = None) -> list[WorkItemHandle]"
            ),
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    error = outcome.step_error
    assert error.category is ErrorCategory.INPUT_VALIDATION
    assert error.boundary_refusal is None
    # The Agent reads the sandbox's rendered refusal, without the code line
    # the summary keeps for the log.
    sentence = error.agent_sentence
    assert "work.list" in sentence
    assert "bogus" in sentence
    assert "Line 3" not in sentence
    assert sentence != error.developer.summary


@pytest.mark.asyncio
async def test_a_failure_the_sandbox_saw_reported_crosses_as_stated_by_its_tool_result() -> (
    None
):
    """EXPFAIL-ONCE-001: the mark and the sentence travel as their own fields.

    The developer `summary` (`Line N: <code>` plus the type and message) is
    unchanged; the Agent sentence and the fact that a reported tool result row
    already states it are structured, never parsed out of `reason`.
    """
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Line 2: await work.complete()\nOperationFailed: developer text",
            "failed_line": 2,
            "tool_calls": [],
            "failure_stated": True,
            "failure_sentence": 'complete() refused for "ship it": not proven.',
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    error = outcome.step_error
    assert (error.expected, error.stated_by_tool_result) == (True, True)
    assert error.agent_sentence == 'complete() refused for "ship it": not proven.'
    assert error.developer.summary == (
        "Line 2: await work.complete()\nOperationFailed: developer text"
    )
    assert error.location == "agent_code:2"


@pytest.mark.asyncio
async def test_an_expected_failure_no_row_stated_is_expected_but_not_stated() -> None:
    """The sentence is the producer's whether or not a row was minted; only the
    reported mark makes a row the place it is stated."""
    outcome = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Line 2: check()\nCheckFailed: developer text",
            "failed_line": 2,
            "tool_calls": [],
            "failure_sentence": "check 'x': 1 of 2 items failed",
            "failure_stated": False,
        },
    )

    assert isinstance(outcome, SandboxFailedOutcome)
    error = outcome.step_error
    assert (error.expected, error.stated_by_tool_result) == (True, False)
    assert error.agent_sentence == "check 'x': 1 of 2 items failed"
    assert error.developer.summary.startswith("Line 2: check()")


@pytest.mark.asyncio
async def test_a_mark_without_a_sentence_is_neither_expected_nor_stated() -> None:
    for extra in (
        {"failure_stated": True},
        {"failure_stated": True, "failure_sentence": ""},
    ):
        outcome = await deserialize_result(
            _Process(),
            {
                "exit": "failure",
                "reason": "Line 2: boom()\nRuntimeError: boom",
                "failed_line": 2,
                "tool_calls": [],
                **extra,
            },
        )

        assert isinstance(outcome, SandboxFailedOutcome)
        error = outcome.step_error
        assert (error.expected, error.stated_by_tool_result) == (False, False)
        assert error.agent_sentence == error.developer.summary


@pytest.mark.asyncio
async def test_a_typed_failure_code_crosses_to_the_step_error_and_its_dashboard_view() -> (
    None
):
    typed = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Line 2: page.goto()\nOperationFailed: developer text",
            "failed_line": 2,
            "tool_calls": [],
            "failure_sentence": "The browser process crashed.",
            "failure_code": "browser_session_crashed",
        },
    )
    untyped = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Line 2: boom()\nRuntimeError: boom",
            "failed_line": 2,
            "tool_calls": [],
        },
    )

    assert isinstance(typed, SandboxFailedOutcome)
    assert isinstance(untyped, SandboxFailedOutcome)
    view = dashboard_step_error(typed.step_error)
    assert view is not None
    assert view.category == "execution_failed"
    assert view.failure_code == "browser_session_crashed"
    assert untyped.step_error.failure_code is None
    # A Step that records no code serializes as it did before the field.
    assert "failure_code" not in untyped.step_error.model_dump(mode="json")


@pytest.mark.asyncio
async def test_the_raised_exception_type_crosses_to_the_step_error() -> None:
    raised = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Line 2: boom()\nRuntimeError: boom at 1.5",
            "failed_line": 2,
            "tool_calls": [],
            "exception_type": "RuntimeError",
        },
    )
    stated = await deserialize_result(
        _Process(),
        {
            "exit": "failure",
            "reason": "Unknown sandbox execution failure",
            "tool_calls": [],
        },
    )

    assert isinstance(raised, SandboxFailedOutcome)
    assert isinstance(stated, SandboxFailedOutcome)
    assert raised.step_error.exception_type == "RuntimeError"
    assert stated.step_error.exception_type is None
    assert "exception_type" not in stated.step_error.model_dump(mode="json")
