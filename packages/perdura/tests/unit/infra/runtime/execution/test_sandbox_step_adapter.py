from __future__ import annotations

import time
from pathlib import Path

import pytest
from helpers.python_values import encoded_python_value, python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.execution.syscall import (
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    ToolPostUseHookContractViolation,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import (
    SandboxContinueOutcome,
    SandboxFailedOutcome,
    SandboxFinishOutcome,
    SandboxStepAdapter,
    SandboxStepOutcome,
    SandboxWaitOutcome,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.python_value import materialize_python_value
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepCompletedExit,
    StepError,
    StepOutput,
)
from perdura.kernel.execution.namespace_generation import NamespacePayloadChecksum
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.kernel.execution.public_value_projection import (
    PythonValueProjectionMode,
    PythonValuePublicProjection,
)
from perdura.kernel.operation.deadline import OperationDeadline
from perdura.kernel.run.commands import RunReturn, RunWait
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)


class _Process:
    def __init__(self, outcome: SandboxStepOutcome | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.handlers: list[object | None] = []
        self.outcome = outcome

    async def start(self) -> None:
        self.calls.append(("start", None))

    async def exec_step(
        self,
        *,
        step_id: StepId,
        step_index: StepSeq,
        canonical_code: str,
        first_operation_ordinal: int,
        deadline_at: OccurredAt,
        kill_at: OccurredAt,
    ) -> SandboxStepOutcome:
        self.calls.append(
            (
                "execute",
                (
                    step_id,
                    step_index,
                    canonical_code,
                    first_operation_ordinal,
                    deadline_at,
                ),
            )
        )
        if self.outcome is not None:
            return self.outcome
        return SandboxContinueOutcome(
            output=StepOutput(value=python_value_ref("step-output")),
            text_output="answer: 42\n",
            tool_calls=(
                ToolCallRecord(
                    tool_name="file.show",
                    invocation_key="step-committed:3",
                    parent_invocation_key=None,
                    args={"args": [], "kwargs": {}},
                    result={"ok": True},
                    duration_ms=4.5,
                    error=None,
                ),
            ),
        )

    def set_syscall_handler(self, handler: object | None) -> None:
        self.handlers.append(handler)

    async def dump_current_task_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes | None:
        del held_buffers
        self.calls.append(("dump_namespace", None))
        return b"namespace"

    async def restore_current_task_namespace(self, payload: bytes) -> None:
        self.calls.append(("restore_namespace", payload))

    async def consume_python_value_transfer(self, uid: str) -> object:
        raise RuntimeError(
            "_Process.consume_python_value_transfer: test process received an "
            f"unexpected Python value transfer; uid={uid!r}"
        )

    def bind_python_value_repository(
        self,
        repository: object,
    ) -> None:
        self.calls.append(("bind_value_repository", repository))

    async def prepare_step_runtime(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        self.calls.append(("prepare_step", preparation.step))
        return AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        )

    async def aclose(self) -> None:
        self.calls.append(("close", None))


class _MissingNamespaceProcess(_Process):
    async def dump_current_task_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes | None:
        del held_buffers
        return None


_STEP_ABORT = ToolPostUseHookContractViolation(
    "plugin='violator_plugin' hook='violator'",
    reply=SandboxSyscallReply(
        operation_id=OperationId("op-write"),
        outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
    ),
)


class _AbortingProcess(_Process):
    async def exec_step(
        self,
        *,
        step_id: StepId,
        step_index: StepSeq,
        canonical_code: str,
        first_operation_ordinal: int,
        deadline_at: OccurredAt,
        kill_at: OccurredAt,
    ) -> SandboxStepOutcome:
        del step_id, step_index, canonical_code, first_operation_ordinal
        del deadline_at, kill_at
        raise _STEP_ABORT


class _SyscallHandler:
    async def __call__(
        self,
        request: SandboxSyscallRequest,
    ) -> SandboxSyscallReply:
        return SandboxSyscallReply(
            operation_id=request.operation_id,
            outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
        )

    async def record_resolved_writes(
        self,
        *,
        step_id: StepId,
        deadline_at: OccurredAt,
        writes: tuple[CapturedFileWrite, ...],
    ) -> None:
        del step_id, deadline_at, writes


_SYSCALL_HANDLER = _SyscallHandler()


def _deadline() -> OperationDeadline:
    return OperationDeadline(deadline_at=OccurredAt(time.time() + 30.0))


def _adapter(
    process: _Process,
    *,
    run_root: Path,
) -> SandboxStepAdapter:
    return SandboxStepAdapter(
        process,
        context_id=ContextId("context-under-test"),
        run_id=RunId("run-under-test"),
        value_repository=FilesystemPythonValueRepository(run_root),
        clock=lambda: OccurredAt(1_753_776_000.0),
        compute_stop_grace_seconds=5.0,
        private_root=run_root,
    )


async def test_adapter_forwards_only_canonical_step_inputs_and_merges_result(
    tmp_path: Path,
) -> None:
    process = _Process(
        SandboxContinueOutcome(
            output=StepOutput(value=python_value_ref("step-output")),
            text_output="answer: 42\n",
            assert_executed=True,
            tool_calls=(
                ToolCallRecord(
                    tool_name="file.show",
                    invocation_key="step-committed:3",
                    parent_invocation_key=None,
                    args={"args": [], "kwargs": {}},
                    result={"ok": True},
                    duration_ms=4.5,
                ),
            ),
        )
    )
    adapter = _adapter(process, run_root=tmp_path)
    deadline = _deadline()

    result = await adapter.execute(
        step_id=StepId("step-committed"),
        step_index=StepSeq(3),
        canonical_code="answer = 42\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-committed"),
            step_index=3,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=deadline,
    )

    assert process.handlers == [_SYSCALL_HANDLER, None]
    assert isinstance(result.exit, StepCompletedExit)
    assert result.exit.output.value == python_value_ref("step-output")
    assert result.execution is not None
    assert result.execution.assert_executed is True
    assert result.execution.canonical_code == "answer = 42\n"
    assert result.execution.execution_result == result.exit.output
    assert result.execution.text_output.display == "answer: 42\n"
    assert result.execution.tool_calls[0].tool_name == "file.show"
    assert result.execution.tool_calls[0].invocation_key == "step-committed:3"
    assert result.transition.kind == "continue"


async def test_adapter_owns_one_explicit_lifecycle_and_namespace_surface(
    tmp_path: Path,
) -> None:
    process = _Process()
    adapter = _adapter(process, run_root=tmp_path)

    await adapter.start()
    assert await adapter.dump_namespace() == b"namespace"
    await adapter.restore_namespace(b"restored")
    await adapter.close()


@pytest.mark.parametrize(
    ("outcome", "expected_result", "expected_transition"),
    [
        (
            SandboxWaitOutcome(
                output=StepOutput(value=python_value_ref("step-output")),
                text_output="waiting\n",
                reason=RunWaitReason(
                    kind=RunWaitReasonKind.REQUESTED,
                ),
            ),
            StepOutput(value=python_value_ref("step-output")),
            "wait",
        ),
        (
            SandboxFailedOutcome(
                step_error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="boom"),
                    agent_sentence="boom",
                    location="agent_code:2",
                ),
                run_error=RunFailure(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="boom"),
                    agent_sentence="boom",
                    exit_code=1,
                ),
                text_output="failed\n",
            ),
            None,
            "continue",
        ),
    ],
)
async def test_adapter_records_all_terminal_sandbox_outcomes(
    outcome: SandboxStepOutcome,
    expected_result: StepOutput | None,
    expected_transition: str,
    tmp_path: Path,
) -> None:
    adapter = _adapter(_Process(outcome), run_root=tmp_path)

    report = await adapter.execute(
        step_id=StepId("step-terminal"),
        step_index=StepSeq(4),
        canonical_code="value = 1\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-terminal"),
            step_index=4,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )

    assert report.execution is not None
    assert report.execution.canonical_code == "value = 1\n"
    assert report.execution.execution_result == expected_result
    assert report.execution.tool_calls == outcome.tool_calls
    assert report.execution.text_output.display == outcome.text_output
    assert report.transition.kind == expected_transition


async def test_sandbox_wait_outcome_is_wait_after_step_not_failed_continue(
    tmp_path: Path,
) -> None:
    """Auto-park emits SandboxWaitOutcome; the live Step adapter must park."""

    adapter = _adapter(
        _Process(
            SandboxWaitOutcome(
                output=StepOutput(value=python_value_ref("step-output")),
                text_output="",
                reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED),
            )
        ),
        run_root=tmp_path,
    )

    report = await adapter.execute(
        step_id=StepId("step-auto-park"),
        step_index=StepSeq(4),
        canonical_code="await handle.get()\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-auto-park"),
            step_index=4,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )

    assert isinstance(report.exit, StepCompletedExit)
    assert isinstance(report.transition, RunWait)
    assert report.transition.kind == "wait"


async def test_adapter_persists_a_finished_python_return_value(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    adapter = SandboxStepAdapter(
        _Process(
            SandboxFinishOutcome(
                return_value=encoded_python_value({"done": True}),
                public_projection=PythonValuePublicProjection(
                    value={"done": True},
                    mode=PythonValueProjectionMode.JSON,
                ),
                text_output="finished\n",
            )
        ),
        context_id=ContextId("context-under-test"),
        run_id=RunId("run-under-test"),
        value_repository=repository,
        clock=lambda: OccurredAt(1_753_776_000.0),
        compute_stop_grace_seconds=5.0,
        private_root=tmp_path,
    )

    report = await adapter.execute(
        step_id=StepId("step-terminal"),
        step_index=StepSeq(4),
        canonical_code="value = 1\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-terminal"),
            step_index=4,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )

    assert isinstance(report.exit, StepCompletedExit)
    assert report.exit.output.value is not None
    assert materialize_python_value(repository.read(report.exit.output.value)) == {
        "done": True
    }
    assert report.exit.output.public_projection == PythonValuePublicProjection(
        value={"done": True},
        mode=PythonValueProjectionMode.JSON,
    )
    assert report.transition.kind == "return"


async def test_two_steps_of_the_same_run_can_each_finish_with_a_different_return_value(
    tmp_path: Path,
) -> None:
    """TASK-RETURN-IDENTITY-SCENARIO-001: reproduces the collision a
    downgrading classifier (e.g. the grounded-write gate) exposes --
    TASK_RETURN_VALUE's identity must not alias across Steps of one Run.

    TASK_RETURN_VALUE's identity is scoped to the Step, not the Task. Scoped to
    the Run, the second execute() call below would raise
    PythonValueIdentityConflict: both Steps would admit under the same Run-wide
    identity, and their return values differ. This does not need the grounded-write
    gate's own machinery to reproduce -- only two Steps of one Run each reaching
    SandboxFinishOutcome, exactly what a prior grounded-write downgrade
    followed by a later Step's genuine return looked like from this
    adapter's own point of view.
    """
    repository = FilesystemPythonValueRepository(tmp_path)

    first_adapter = SandboxStepAdapter(
        _Process(
            SandboxFinishOutcome(
                return_value=encoded_python_value({"first": True}), text_output=""
            )
        ),
        context_id=ContextId("context-under-test"),
        run_id=RunId("run-under-test"),
        value_repository=repository,
        clock=lambda: OccurredAt(1_753_776_000.0),
        compute_stop_grace_seconds=5.0,
        private_root=tmp_path,
    )
    first_report = await first_adapter.execute(
        step_id=StepId("step-one"),
        step_index=StepSeq(1),
        canonical_code="value = 1\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-one"),
            step_index=1,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )

    second_adapter = SandboxStepAdapter(
        _Process(
            SandboxFinishOutcome(
                return_value=encoded_python_value({"second": True}), text_output=""
            )
        ),
        context_id=ContextId("context-under-test"),
        run_id=RunId("run-under-test"),
        value_repository=repository,
        clock=lambda: OccurredAt(1_753_776_100.0),
        compute_stop_grace_seconds=5.0,
        private_root=tmp_path,
    )
    second_report = await second_adapter.execute(
        step_id=StepId("step-two"),
        step_index=StepSeq(2),
        canonical_code="value = 2\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-two"),
            step_index=2,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )

    assert isinstance(first_report.exit, StepCompletedExit)
    assert isinstance(second_report.exit, StepCompletedExit)
    assert first_report.exit.output.value is not None
    assert second_report.exit.output.value is not None
    assert materialize_python_value(
        repository.read(first_report.exit.output.value)
    ) == {"first": True}
    assert materialize_python_value(
        repository.read(second_report.exit.output.value)
    ) == {"second": True}


async def test_same_step_finishing_twice_with_the_same_value_stays_idempotent(
    tmp_path: Path,
) -> None:
    """TASK-RETURN-IDENTITY-SCENARIO-002: a regression guard, not a gap this
    change closes -- the Step-scoped identity must not remove the existing
    same-bytes-under-one-identity idempotency."""

    repository = FilesystemPythonValueRepository(tmp_path)

    def _adapter_for(step_id: StepId) -> SandboxStepAdapter:
        return SandboxStepAdapter(
            _Process(
                SandboxFinishOutcome(
                    return_value=encoded_python_value({"done": True}), text_output=""
                )
            ),
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            value_repository=repository,
            clock=lambda: OccurredAt(1_753_776_000.0),
            compute_stop_grace_seconds=5.0,
            private_root=tmp_path,
        )

    first_report = await _adapter_for(StepId("step-repeat")).execute(
        step_id=StepId("step-repeat"),
        step_index=StepSeq(1),
        canonical_code="value = 1\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-repeat"),
            step_index=1,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )
    second_report = await _adapter_for(StepId("step-repeat")).execute(
        step_id=StepId("step-repeat"),
        step_index=StepSeq(1),
        canonical_code="value = 1\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-repeat"),
            step_index=1,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )

    assert isinstance(first_report.exit, StepCompletedExit)
    assert isinstance(second_report.exit, StepCompletedExit)
    assert first_report.exit.output.value is not None
    assert second_report.exit.output.value is not None
    assert materialize_python_value(
        repository.read(first_report.exit.output.value)
    ) == {"done": True}
    assert materialize_python_value(
        repository.read(second_report.exit.output.value)
    ) == {"done": True}


async def test_a_finished_return_value_carries_its_sandbox_excerpt_to_the_run_result(
    tmp_path: Path,
) -> None:
    adapter = SandboxStepAdapter(
        _Process(
            SandboxFinishOutcome(
                return_value=encoded_python_value({"done": True}),
                text_output="finished\n",
                value_excerpt="{'done': True}",
            )
        ),
        context_id=ContextId("context-under-test"),
        run_id=RunId("run-under-test"),
        value_repository=FilesystemPythonValueRepository(tmp_path),
        clock=lambda: OccurredAt(1_753_776_000.0),
        compute_stop_grace_seconds=5.0,
        private_root=tmp_path,
    )

    report = await adapter.execute(
        step_id=StepId("step-terminal"),
        step_index=StepSeq(4),
        canonical_code="value = 1\n",
        runtime_context=runtime_context(
            context_id=ContextId("context-under-test"),
            run_id=RunId("run-under-test"),
            step_id=StepId("step-terminal"),
            step_index=4,
        ).decode(),
        first_operation_ordinal=2,
        syscall_handler=_SYSCALL_HANDLER,
        deadline=_deadline(),
    )

    assert isinstance(report.exit, StepCompletedExit)
    assert report.exit.output.value_excerpt == "{'done': True}"
    assert isinstance(report.transition, RunReturn)
    assert report.transition.value == report.exit.output.value


async def test_adapter_rejects_missing_namespace_generation(tmp_path: Path) -> None:
    adapter = _adapter(_MissingNamespaceProcess(), run_root=tmp_path)

    try:
        await adapter.dump_namespace()
    except RuntimeError as error:
        assert "no current namespace" in str(error)
    else:
        raise AssertionError("missing namespace was accepted")


async def test_adapter_rejects_operation_ordinal_collision_with_decision(
    tmp_path: Path,
) -> None:
    adapter = _adapter(_Process(), run_root=tmp_path)

    try:
        await adapter.execute(
            step_id=StepId("step-committed"),
            step_index=StepSeq(0),
            canonical_code="answer = 42\n",
            runtime_context=runtime_context(
                context_id=ContextId("context-under-test"),
                run_id=RunId("run-under-test"),
                step_id=StepId("step-committed"),
            ).decode(),
            first_operation_ordinal=1,
            syscall_handler=_SYSCALL_HANDLER,
            deadline=_deadline(),
        )
    except ValueError as error:
        assert "expected=2 actual=1" in str(error)
    else:
        raise AssertionError("decision OperationId collision was accepted")


async def test_adapter_propagates_a_syscall_handler_step_abort(
    tmp_path: Path,
) -> None:
    process = _AbortingProcess()
    adapter = _adapter(process, run_root=tmp_path)

    with pytest.raises(ToolPostUseHookContractViolation) as raised:
        await adapter.execute(
            step_id=StepId("step-committed"),
            step_index=StepSeq(3),
            canonical_code="answer = 42\n",
            runtime_context=runtime_context(
                context_id=ContextId("context-under-test"),
                run_id=RunId("run-under-test"),
                step_id=StepId("step-committed"),
                step_index=3,
            ).decode(),
            first_operation_ordinal=2,
            syscall_handler=_SYSCALL_HANDLER,
            deadline=_deadline(),
        )

    assert raised.value is _STEP_ABORT
    assert "violator_plugin" in str(raised.value)
    assert process.handlers == [_SYSCALL_HANDLER, None]
