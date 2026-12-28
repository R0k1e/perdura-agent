"""One narrow host adapter for canonical Step execution in a sandbox."""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum, unique
from functools import partial
from pathlib import Path
from typing import Annotated, Literal, Protocol

from anyio import to_thread
from opentelemetry import trace
from perdura.abi.execution.file_read_capture import CapturedFileRead
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.python_value import HandleResultRef
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.abi.execution.sandbox import OnSyscallCallback
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.runtime.execution.long_text_spill import spill_json_value
from perdura.infra.runtime.execution.python_result import admit_python_result
from perdura.infra.runtime.execution.step_text_output import build_step_text_output
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.models import (
    StepCompletedExit,
    StepError,
    StepErroredExit,
    StepExecutionRecord,
    StepExitKind,
    StepFailedExit,
    StepOutput,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.kernel.execution.public_value_projection import PythonValuePublicProjection
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueRepository,
    PythonValueSlot,
)
from perdura.kernel.execution.runtime_context import (
    RecordedStepRuntimeContext,
    StepRuntimeContext,
)
from perdura.kernel.execution.sandbox_errors import SandboxCrashError
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.operation.deadline import OperationDeadline
from perdura.kernel.run.commands import RunContinue, RunFail, RunReturn, RunWait
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.primitive.identities import ContextId, OccurredAt, RunId, StepId, StepSeq
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL
from pydantic import BaseModel, ConfigDict, Field


class SandboxResourceUsage(BaseModel):
    """Sandbox process cost of one Step, as reported by the sandbox.

    Telemetry only: absent when the peer did not report it or reported it
    malformed, and never part of any Step decision.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_cpu_ms: float | None = None
    system_cpu_ms: float | None = None
    max_rss_kb: float | None = None


def _record_resource_usage(usage: SandboxResourceUsage | None) -> None:
    """Attach the sandbox process cost of this Step to the execution span.

    The adapter call runs inside the Step's execute span, so the figures land
    on the phase they describe rather than on an orphan span raised from the
    IPC reader task.
    """
    if usage is None:
        return
    span = trace.get_current_span()
    if usage.user_cpu_ms is not None:
        span.set_attribute("sandbox.user_cpu_ms", usage.user_cpu_ms)
    if usage.system_cpu_ms is not None:
        span.set_attribute("sandbox.system_cpu_ms", usage.system_cpu_ms)
    if usage.max_rss_kb is not None:
        span.set_attribute("sandbox.max_rss_kb", usage.max_rss_kb)


@unique
class SandboxOutcomeKind(StrEnum):
    CONTINUE = "continue"
    FINISH = "finish"
    WAIT = "wait"
    FAILED = "failed"


class SandboxContinueOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[SandboxOutcomeKind.CONTINUE] = SandboxOutcomeKind.CONTINUE
    output: StepOutput
    text_output: str
    resource_usage: SandboxResourceUsage | None = None
    assert_executed: bool = False
    tool_calls: tuple[ToolCallRecord, ...] = ()
    captured_file_writes: tuple[CapturedFileWrite, ...] = ()
    captured_file_reads: tuple[CapturedFileRead, ...] = ()
    workdir_delta: WorkdirSnapshotDelta = WorkdirSnapshotDelta()


class SandboxFinishOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    kind: Literal[SandboxOutcomeKind.FINISH] = SandboxOutcomeKind.FINISH
    return_value: PythonValueGraph | HandleResultRef
    returned_string: str | None = None
    # Taken in the sandbox while `return_value` was still a live object.
    value_excerpt: str | None = None
    public_projection: PythonValuePublicProjection | None = None
    text_output: str
    resource_usage: SandboxResourceUsage | None = None
    assert_executed: bool = False
    tool_calls: tuple[ToolCallRecord, ...] = ()
    captured_file_writes: tuple[CapturedFileWrite, ...] = ()
    captured_file_reads: tuple[CapturedFileRead, ...] = ()
    workdir_delta: WorkdirSnapshotDelta = WorkdirSnapshotDelta()


class SandboxWaitOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[SandboxOutcomeKind.WAIT] = SandboxOutcomeKind.WAIT
    output: StepOutput
    text_output: str
    reason: RunWaitReason
    resource_usage: SandboxResourceUsage | None = None
    assert_executed: bool = False
    tool_calls: tuple[ToolCallRecord, ...] = ()
    captured_file_writes: tuple[CapturedFileWrite, ...] = ()
    captured_file_reads: tuple[CapturedFileRead, ...] = ()
    workdir_delta: WorkdirSnapshotDelta = WorkdirSnapshotDelta()


class SandboxFailedOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[SandboxOutcomeKind.FAILED] = SandboxOutcomeKind.FAILED
    step_error: StepError
    run_error: RunFailure
    run_failure: bool = False
    text_output: str
    resource_usage: SandboxResourceUsage | None = None
    assert_executed: bool = False
    tool_calls: tuple[ToolCallRecord, ...] = ()
    captured_file_writes: tuple[CapturedFileWrite, ...] = ()
    captured_file_reads: tuple[CapturedFileRead, ...] = ()
    workdir_delta: WorkdirSnapshotDelta = WorkdirSnapshotDelta()


SandboxStepOutcome = Annotated[
    SandboxContinueOutcome
    | SandboxFinishOutcome
    | SandboxWaitOutcome
    | SandboxFailedOutcome,
    Field(discriminator="kind"),
]


class SandboxStepProcess(Protocol):
    """The sole subprocess capability consumed by SandboxStepAdapter."""

    async def start(self) -> None: ...

    async def exec_step(
        self,
        *,
        step_id: StepId,
        step_index: StepSeq,
        canonical_code: str,
        first_operation_ordinal: int,
        deadline_at: OccurredAt,
        kill_at: OccurredAt,
    ) -> SandboxStepOutcome: ...

    def set_syscall_handler(self, handler: OnSyscallCallback | None) -> None: ...

    async def dump_current_task_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes | None: ...

    async def restore_current_task_namespace(self, payload: bytes) -> None: ...

    async def consume_python_value_transfer(self, uid: str) -> PythonValueGraph: ...

    def bind_python_value_repository(
        self,
        repository: PythonValueRepository,
    ) -> None: ...

    async def prepare_step_runtime(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation: ...

    async def apply_handle_states(
        self,
        assignments: tuple[HandleStateAssignment, ...],
    ) -> None: ...

    async def aclose(self) -> None: ...


class SandboxStepAdapter:
    """Bind lifecycle, execution, effects, and namespace to one subprocess."""

    def __init__(
        self,
        process: SandboxStepProcess,
        *,
        context_id: ContextId,
        run_id: RunId,
        value_repository: PythonValueRepository,
        clock: Callable[[], OccurredAt],
        compute_stop_grace_seconds: float,
        private_root: Path,
    ) -> None:
        self._process = process
        self._compute_stop_grace_seconds = compute_stop_grace_seconds
        self._context_id = context_id
        self._run_id = run_id
        self._value_repository = value_repository
        self._clock = clock
        self._private_root = private_root

    def _text_output(
        self, text: str, step_id: StepId, step_index: StepSeq
    ) -> StepTextOutput:
        """One Step's durable output, with its body published when it has one.

        LARGE-VALUE-001. Every `StepExecutionRecord` this adapter builds routes
        through here, so a record can never be constructed holding a display
        without the body that display omitted. The producer identity matches
        the one this adapter already uses for a Step's return value, so a
        Step's objects share one producer scope in the store.
        """

        return build_step_text_output(
            text,
            producer=PythonValueProducer(
                kind=PythonValueProducerKind.STEP,
                producer_id=PythonValueProducerId(
                    str(
                        derive_intent_digest(
                            "run-step-value",
                            str(self._context_id),
                            str(self._run_id),
                            str(step_id),
                        )
                    )
                ),
            ),
            repository=self._value_repository,
            created_at=self._clock(),
            private_root=self._private_root,
            step_index=int(step_index),
        )

    def _spill_tool_calls(
        self, calls: tuple[ToolCallRecord, ...]
    ) -> tuple[ToolCallRecord, ...]:
        created_at = self._clock()
        return tuple(
            call.model_copy(
                update={
                    "args": spill_json_value(
                        call.args,
                        repository=self._value_repository,
                        created_at=created_at,
                    ),
                    "result": spill_json_value(
                        call.result,
                        repository=self._value_repository,
                        created_at=created_at,
                    ),
                }
            )
            for call in calls
        )

    async def start(self) -> None:
        try:
            await self._process.start()
        except SandboxCrashError as crash:
            if crash.interruption is not None:
                raise crash.interruption from crash
            raise

    async def execute(
        self,
        *,
        step_id: StepId,
        step_index: StepSeq,
        canonical_code: str,
        runtime_context: StepRuntimeContext,
        first_operation_ordinal: int,
        syscall_handler: OnSyscallCallback,
        deadline: OperationDeadline,
    ) -> StepExecutionReport:
        if first_operation_ordinal != FIRST_SANDBOX_OPERATION_ORDINAL:
            raise ValueError(
                "SandboxStepAdapter.execute: first sandbox operation must follow "
                "the committed decision operation; "
                f"expected={FIRST_SANDBOX_OPERATION_ORDINAL} "
                f"actual={first_operation_ordinal}"
            )
        self._process.set_syscall_handler(syscall_handler)
        # The Agent code block runs inside this call. Measuring here is the one
        # place that sees the whole block regardless of which outcome it takes,
        # and the value is fixed before the Step exit Command is built.
        started_at = time.perf_counter()
        try:
            outcome = await self._process.exec_step(
                step_id=step_id,
                step_index=step_index,
                canonical_code=canonical_code,
                first_operation_ordinal=first_operation_ordinal,
                deadline_at=deadline.deadline_at,
                kill_at=OccurredAt(
                    float(deadline.deadline_at) + self._compute_stop_grace_seconds
                ),
            )
        except SandboxCrashError as error:
            execution_ms = (time.perf_counter() - started_at) * 1000
            # Re-raised as the same kind of crash, not as the base one: what
            # this adds is the execution record, and the concrete type is what
            # says why the process died -- the one thing the failure classifier
            # reads to decide whether replacing the attempt could help.
            raise type(error)(
                str(error),
                returncode=error.returncode,
                signal=error.signal,
                text_output=error.text_output,
                execution=StepExecutionRecord(
                    canonical_code=canonical_code,
                    runtime_context=RecordedStepRuntimeContext.record(runtime_context),
                    execution_result=None,
                    text_output=self._text_output(
                        error.text_output, step_id, step_index
                    ),
                    execution_ms=execution_ms,
                    tool_calls=(),
                ),
            ) from error
        finally:
            execution_ms = (time.perf_counter() - started_at) * 1000
            self._process.set_syscall_handler(None)
        _record_resource_usage(outcome.resource_usage)
        tool_calls = self._spill_tool_calls(outcome.tool_calls)
        if isinstance(outcome, SandboxContinueOutcome):
            return StepExecutionReport(
                exit=StepCompletedExit(
                    kind=StepExitKind.COMPLETED, output=outcome.output
                ),
                transition=RunContinue(),
                execution=StepExecutionRecord(
                    canonical_code=canonical_code,
                    runtime_context=RecordedStepRuntimeContext.record(runtime_context),
                    execution_result=outcome.output,
                    text_output=self._text_output(
                        outcome.text_output, step_id, step_index
                    ),
                    execution_ms=execution_ms,
                    assert_executed=outcome.assert_executed,
                    tool_calls=tool_calls,
                ),
                captured_file_writes=outcome.captured_file_writes,
                captured_file_reads=outcome.captured_file_reads,
                workdir_delta=outcome.workdir_delta,
            )
        if isinstance(outcome, SandboxFinishOutcome):
            admit_result = partial(
                admit_python_result,
                outcome.return_value,
                repository=self._value_repository,
                producer=PythonValueProducer(
                    kind=PythonValueProducerKind.STEP,
                    # Step-scoped, not Task-scoped: a Step's admitted return
                    # value must not alias another Step's of the same Task.
                    # A kernel-side classifier (e.g. the grounded-write gate)
                    # can downgrade this Step's own TaskSucceedAfterStep to
                    # TaskContinueAfterStep after this admission already ran
                    # -- a later Step's own genuine return must not then
                    # collide with this one's now-irrelevant value under one
                    # shared, immutable Task-wide identity: a return value's
                    # identity is scoped to its Step, not to the Task.
                    producer_id=PythonValueProducerId(
                        str(
                            derive_intent_digest(
                                "run-step-value",
                                str(self._context_id),
                                str(self._run_id),
                                str(step_id),
                            )
                        )
                    ),
                ),
                slot=PythonValueSlot.STEP_RETURN_VALUE,
                created_at=self._clock(),
                owner_context_id=self._context_id,
                owner_run_id=self._run_id,
            )
            result_reference = await to_thread.run_sync(admit_result)
            output = StepOutput(
                value=result_reference,
                value_excerpt=outcome.value_excerpt,
                public_projection=outcome.public_projection,
            )
            return StepExecutionReport(
                exit=StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
                transition=RunReturn(value=result_reference),
                returned_string=outcome.returned_string,
                execution=StepExecutionRecord(
                    canonical_code=canonical_code,
                    runtime_context=RecordedStepRuntimeContext.record(runtime_context),
                    execution_result=output,
                    text_output=self._text_output(
                        outcome.text_output, step_id, step_index
                    ),
                    execution_ms=execution_ms,
                    assert_executed=outcome.assert_executed,
                    tool_calls=tool_calls,
                ),
                captured_file_writes=outcome.captured_file_writes,
                captured_file_reads=outcome.captured_file_reads,
                workdir_delta=outcome.workdir_delta,
            )
        if isinstance(outcome, SandboxWaitOutcome):
            return StepExecutionReport(
                exit=StepCompletedExit(
                    kind=StepExitKind.COMPLETED, output=outcome.output
                ),
                transition=RunWait(message_ids=(), reason=outcome.reason),
                execution=StepExecutionRecord(
                    canonical_code=canonical_code,
                    runtime_context=RecordedStepRuntimeContext.record(runtime_context),
                    execution_result=outcome.output,
                    text_output=self._text_output(
                        outcome.text_output, step_id, step_index
                    ),
                    execution_ms=execution_ms,
                    assert_executed=outcome.assert_executed,
                    tool_calls=tool_calls,
                ),
                captured_file_writes=outcome.captured_file_writes,
                captured_file_reads=outcome.captured_file_reads,
                workdir_delta=outcome.workdir_delta,
            )
        return StepExecutionReport(
            exit=(
                StepErroredExit(kind=StepExitKind.ERROR, error=outcome.step_error)
                if outcome.run_failure
                else StepFailedExit(kind=StepExitKind.FAILED, error=outcome.step_error)
            ),
            transition=(
                RunFail(
                    error=outcome.run_error,
                    origin=RunFailureClaimOrigin.AGENT_CLAIMED,
                )
                if outcome.run_failure
                else RunContinue()
            ),
            execution=StepExecutionRecord(
                canonical_code=canonical_code,
                runtime_context=RecordedStepRuntimeContext.record(runtime_context),
                execution_result=None,
                text_output=self._text_output(outcome.text_output, step_id, step_index),
                execution_ms=execution_ms,
                assert_executed=outcome.assert_executed,
                tool_calls=outcome.tool_calls,
            ),
            captured_file_writes=outcome.captured_file_writes,
            captured_file_reads=outcome.captured_file_reads,
            workdir_delta=outcome.workdir_delta,
        )

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        payload = await self._process.dump_current_task_namespace(
            held_buffers=held_buffers
        )
        if payload is None:
            raise RuntimeError(
                "SandboxStepAdapter.dump_namespace: sandbox has no current namespace"
            )
        return payload

    async def restore_namespace(self, payload: bytes) -> None:
        if payload == b"":
            raise ValueError(
                "SandboxStepAdapter.restore_namespace: generation payload is empty"
            )
        await self._process.restore_current_task_namespace(payload)

    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        return await self._process.prepare_step_runtime(preparation)

    async def apply_handle_states(
        self,
        assignments: tuple[HandleStateAssignment, ...],
    ) -> None:
        await self._process.apply_handle_states(assignments)

    async def close(self) -> None:
        await self._process.aclose()


__all__ = [
    "SandboxContinueOutcome",
    "SandboxFailedOutcome",
    "SandboxFinishOutcome",
    "SandboxOutcomeKind",
    "SandboxStepAdapter",
    "SandboxStepOutcome",
    "SandboxStepProcess",
    "SandboxWaitOutcome",
]
