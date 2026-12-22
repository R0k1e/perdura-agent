"""Host-side subprocess outcomes and the process capability consumed by the adapter."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, Protocol

from perdura.abi.execution.file_read_capture import CapturedFileRead
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.python_value import HandleResultRef
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.abi.execution.sandbox import OnSyscallCallback
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.context.code_run_state import CodeDecisionRequest
from perdura.kernel.execution.models import StepError, StepOutput
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.kernel.execution.public_value_projection import PythonValuePublicProjection
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueRepository,
)
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import OccurredAt, StepId, StepSeq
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
    code_decision: CodeDecisionRequest | None = None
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


__all__ = [
    "SandboxContinueOutcome",
    "SandboxFailedOutcome",
    "SandboxFinishOutcome",
    "SandboxOutcomeKind",
    "SandboxResourceUsage",
    "SandboxStepOutcome",
    "SandboxStepProcess",
    "SandboxWaitOutcome",
]
