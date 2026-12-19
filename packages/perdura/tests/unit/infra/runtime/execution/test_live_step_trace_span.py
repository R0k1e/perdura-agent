"""Behavior tests for the Step root span emitted by the live Step runtime.

The Step span is the trace anchor every other runtime span hangs under, so
these tests assert the identity attributes the trace read model filters on,
the parentage a waterfall depends on, and that a failed Step is visible as an
error without changing what the runtime executed.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.long_context_history import long_context
from helpers.python_values import encoded_python_value, python_value_ref
from helpers.runtime_context import runtime_context
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode, Tracer
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.app.recorded_step_decision import RecordedStepInputFailed
from perdura.infra.runtime.execution.live_step_execution import (
    LiveAgentStepExecution,
    StepInputResolver,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepCompletedExit,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_state import (
    StepRuntimePreparation,
)
from perdura.kernel.operation.deadline import OperationDeadline, create_local_deadline
from perdura.kernel.run.commands import RunContinue
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    StepSeq,
)

_STATE = long_context(
    runs=1,
    steps_per_run=4,
    messages_per_run=0,
).state
_RUN = _STATE.runs[-1]
_STEP = _STATE.step(_RUN.step_ids[-1])
CONTEXT_ID = _STATE.record.context_id
RUN_ID = _RUN.invocation.run_id
STEP_ID = _STEP.step_id


class _ContextReader:
    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != CONTEXT_ID:
            raise ValueError("Foreign Context")
        return _STATE


def _execution() -> CommittedStepExecution:
    return CommittedStepExecution(
        goal_signature=_STATE.record.goal_signature,
        run=_RUN,
        attempt=AttemptOrdinal(1),
        step_id=STEP_ID,
        step_index=StepSeq(3),
        step_started_message_id=_STEP.started_message_id,
        agent_context=AgentContext(
            definition=AgentDefinition(
                base_instructions=("Do the task.",),
            ),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id=CONTEXT_ID,
                    goal=_STATE.record.goal,
                ),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id="provider/model"),
        prior_turns=(),
        window_policy=_window_policy(),
        mode=StepMode.NORMAL,
        code_history_compaction=None,
        occurred_at=1.0,
    )


def _completion() -> ModelCompletion:
    return ModelCompletion(
        content="Returning the computed result.",
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(
                call_id="call-test",
                name="execute_python",
                arguments={"code": "result = 42\n"},
            ),
        ),
        usage=UsageMetrics(
            input_tokens=1,
            cached_input_tokens=0,
            output_tokens=1,
            total_tokens=2,
            total_cost=0.0,
        ),
    )


def _window_policy() -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=8,
        code_context_keep_steps=8,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


class _PreparationResolver:
    def resolve(self, execution: CommittedStepExecution) -> StepRuntimePreparation:
        context = runtime_context(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=execution.step_id,
            step_index=int(execution.step_index),
        ).decode()
        return StepRuntimePreparation(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=execution.step_id,
            endpoint_id=context.endpoint_id,
            step=execution.step_index,
            user_root=Path("/context/run"),
            workdir=Path("/context/run"),
            shared=Path("/context/shared"),
            started_at=context.started_at,
            arguments=encoded_python_value({}),
            return_contract=None,
            context=context.context,
            mailbox=execution.agent_context.visible_messages,
            dashboard=context.dashboard,
        )


@dataclass
class _InputResolver:
    completion: ModelCompletion
    child_span_name: str | None = None
    tracer: Tracer | None = None

    async def resolve(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: OperationDeadline | None,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion:
        del execution, snapshot, deadline, execution_deadline
        if self.child_span_name is not None and self.tracer is not None:
            with self.tracer.start_as_current_span(self.child_span_name):
                pass
        return self.completion

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None:
        del execution
        return None


async def _run(
    runtime: LiveAgentStepExecution,
    execution: CommittedStepExecution,
) -> StepExecutionReport:
    return await runtime.run(
        execution,
        execution_deadline=create_local_deadline(60.0),
    )


class _FailedInputResolver:
    async def resolve(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: OperationDeadline | None,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion:
        del execution, snapshot, deadline, execution_deadline
        raise RecordedStepInputFailed(
            SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("ProviderUnavailable"),
                developer=DeveloperDiagnostic(summary="provider unavailable"),
                agent_sentence="provider unavailable",
                details={},
            )
        )

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None:
        del execution
        return None


@dataclass
class _Sandbox:
    executed_code: list[str] = field(default_factory=list)

    async def start(self) -> None:
        return None

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        self.executed_code.append(str(kwargs["canonical_code"]))
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        return b"namespace"

    async def restore_namespace(self, payload: bytes) -> None:
        del payload

    async def prepare_step(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        del preparation
        return AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        )

    async def apply_handle_states(
        self, assignments: tuple[HandleStateAssignment, ...]
    ) -> None:
        if assignments:
            raise ValueError("Tracing fixture has no Handle bindings")

    async def close(self) -> None:
        return None


async def _syscall_handler(request: SandboxSyscallRequest) -> SandboxSyscallReply:
    raise AssertionError(f"unexpected syscall request: {request!r}")


@pytest.fixture()
def recorded_tracer(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[InMemorySpanExporter, Tracer]]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    monkeypatch.setattr(
        "perdura.infra.runtime.execution.live_step_execution.get_tracer",
        lambda: tracer,
    )
    yield exporter, tracer
    provider.shutdown()


def _step_span(exporter: InMemorySpanExporter) -> ReadableSpan:
    return next(span for span in exporter.get_finished_spans() if span.name == "step")


def _runtime(resolver: StepInputResolver, sandbox: _Sandbox) -> LiveAgentStepExecution:
    return LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=_RUN,
        handle_classes=HandleClassRegistry(),
        input_resolver=resolver,
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_ContextReader(),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )


@pytest.mark.anyio
async def test_step_span_carries_job_task_and_step_identity(
    recorded_tracer: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = recorded_tracer
    await _run(_runtime(_InputResolver(_completion()), _Sandbox()), _execution())

    attributes = _step_span(exporter).attributes
    assert attributes is not None
    assert attributes["perdura.context_id"] == str(CONTEXT_ID)
    assert attributes["perdura.run_id"] == str(RUN_ID)
    assert attributes["perdura.step_id"] == str(STEP_ID)
    assert attributes["perdura.step_seq"] == 3
    assert attributes["perdura.step_mode"] == StepMode.NORMAL.value


@pytest.mark.anyio
async def test_runtime_spans_belong_to_the_step_trace(
    recorded_tracer: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, tracer = recorded_tracer
    resolver = _InputResolver(
        _completion(),
        child_span_name="llm.complete",
        tracer=tracer,
    )
    await _run(_runtime(resolver, _Sandbox()), _execution())

    # A runtime span is a descendant of the Step root, not necessarily its
    # direct child: the Step's own phase spans sit in between.
    step = _step_span(exporter)
    child = next(
        span for span in exporter.get_finished_spans() if span.name == "llm.complete"
    )
    assert child.parent is not None
    assert child.context.trace_id == step.context.trace_id


@pytest.mark.anyio
async def test_step_phases_are_recorded_as_spans_under_the_step(
    recorded_tracer: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = recorded_tracer
    await _run(_runtime(_InputResolver(_completion()), _Sandbox()), _execution())

    step = _step_span(exporter)
    phases = [
        span
        for span in exporter.get_finished_spans()
        if span.name in {"step.prepare", "step.decision", "step.execute"}
    ]
    assert [span.name for span in phases] == [
        "step.prepare",
        "step.decision",
        "step.execute",
    ]
    assert all(span.parent is not None for span in phases)
    assert all(
        span.parent is not None and span.parent.span_id == step.context.span_id
        for span in phases
    )


@pytest.mark.anyio
async def test_failed_decision_marks_its_phase_span_as_an_error(
    recorded_tracer: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = recorded_tracer
    await _run(_runtime(_FailedInputResolver(), _Sandbox()), _execution())

    decision = next(
        span for span in exporter.get_finished_spans() if span.name == "step.decision"
    )
    assert decision.status.status_code is StatusCode.ERROR
    assert not [
        span for span in exporter.get_finished_spans() if span.name == "step.execute"
    ]


@pytest.mark.anyio
async def test_successful_step_span_is_not_an_error(
    recorded_tracer: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = recorded_tracer
    await _run(_runtime(_InputResolver(_completion()), _Sandbox()), _execution())

    assert _step_span(exporter).status.status_code is not StatusCode.ERROR


@pytest.mark.anyio
async def test_failed_step_span_records_the_failure_summary(
    recorded_tracer: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = recorded_tracer
    report = await _run(_runtime(_FailedInputResolver(), _Sandbox()), _execution())

    assert report.exit.kind is StepExitKind.ERROR
    status = _step_span(exporter).status
    assert status.status_code is StatusCode.ERROR
    assert status.description == "provider unavailable"


@pytest.mark.anyio
async def test_tracing_does_not_change_what_the_step_executes(
    recorded_tracer: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = recorded_tracer
    sandbox = _Sandbox()
    report = await _run(_runtime(_InputResolver(_completion()), sandbox), _execution())

    assert report.exit.kind is StepExitKind.COMPLETED
    assert (
        len([span for span in exporter.get_finished_spans() if span.name == "step"])
        == 1
    )
