"""Behavior of the attention groups the observability page reports."""

from __future__ import annotations

import pytest
from helpers.conversation_state import conversation_of
from helpers.long_context_history import long_context
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from helpers.upgraded_history import upgraded_state
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.observability import AttentionKind
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.diagnostics.attention import build_attention_view
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.models import RunNameEntry, RunRecord
from perdura.kernel.run.name_record import RunNameRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("long-context")
_HOST_RUN = "application-current"
_RUN_ID = RunId("run-0")
_OTHER_RUN_ID = RunId("run-1")
_THIRD_RUN_ID = RunId("run-2")
_RUN_NAMES = {
    _RUN_ID: "Inspect recorded evidence",
    _OTHER_RUN_ID: "Review remaining evidence",
    _THIRD_RUN_ID: "Recheck the evidence",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _Runtime:
    def __init__(self, state: ContextState) -> None:
        self._state = state

    def context_ids(self) -> tuple[ContextId, ...]:
        return (_CONTEXT_ID,)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        if context_id != _CONTEXT_ID:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        return self._state


_BASE = long_context(runs=1, steps_per_run=1, messages_per_run=0).state


def _run(run_id: RunId, *, phase: RunPhase = RunPhase.PAUSED) -> RunRecord:
    return _BASE.runs[0].model_copy(
        update={
            "invocation": _BASE.runs[0].invocation.model_copy(
                update={
                    "run_id": run_id,
                    "operation_id": OperationId(f"{run_id}:admitted"),
                }
            ),
            "phase": phase,
            "settled_at": OccurredAt(2.0),
            "step_ids": (),
        }
    )


def _step(
    index: int,
    *,
    terminal: StepTerminal | None,
    tool_calls: tuple[ToolCallRecord, ...] = (),
    run_id: RunId = _RUN_ID,
    settled_at: float = 1.0,
) -> StepProjection:
    return StepProjection(
        step_id=StepId(f"step-{index}"),
        context_id=_CONTEXT_ID,
        run_id=run_id,
        seq=StepSeq(index),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"step-{index}-started"),
        started_at=OccurredAt(1.0),
        inbox_message_ids=(),
        terminal_message_id=None
        if terminal is None
        else MessageId(f"step-{index}-end"),
        terminal_at=None if terminal is None else OccurredAt(settled_at),
        terminal=terminal,
        execution=StepExecutionRecord(
            execution_ms=0.0,
            canonical_code="return None",
            runtime_context=runtime_context(
                step_index=index,
                context_id=_CONTEXT_ID,
                run_id=run_id,
                step_id=StepId(f"step-{index}"),
            ),
            execution_result=None
            if terminal is None or terminal.kind is not StepTerminalKind.COMPLETED
            else terminal.output,
            text_output="",
            tool_calls=tool_calls,
        ),
    )


def _failed_step_terminal(summary: str) -> StepTerminal:
    return StepTerminal(
        kind=StepTerminalKind.FAILED,
        output=None,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary=summary),
            agent_sentence=summary,
            location="step",
        ),
        failure_origin=StepFailureOrigin.LIVE,
    )


def _completed_step_terminal() -> StepTerminal:
    return StepTerminal(
        kind=StepTerminalKind.COMPLETED,
        output=StepOutput(value=python_value_ref("step-output")),
        error=None,
    )


def _failed_tool(name: str, *, error: str) -> ToolCallRecord:
    return ToolCallRecord(
        tool_name=name,
        invocation_key=f"{name}-{error}",
        args={},
        result=None,
        duration_ms=1.0,
        error=error,
    )


def _operation(
    step_index: int,
    *,
    name: str,
    outcome: OperationOutcome,
    terminal_at: float,
    raised_by: ToolCallRecord | None = None,
) -> NativeOperationRecord:
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"op-{step_index}-{name}-{outcome.value}"),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        origin=StepOperationOrigin(step_id=StepId(f"step-{step_index}")),
        request=SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
            invocation_key=None if raised_by is None else raised_by.invocation_key,
        ),
        request_message_id=MessageId(f"op-{step_index}-{name}-requested"),
        deadline_at=OccurredAt(terminal_at + 30.0),
        requested_at=OccurredAt(max(0.0, terminal_at - 1.0)),
        phase=OperationPhase.SETTLED,
        outcome=outcome,
        terminal_message_id=MessageId(f"op-{step_index}-{name}-terminal"),
        terminal_at=OccurredAt(terminal_at),
        result=(
            SyscallResult(value=None) if outcome is OperationOutcome.SUCCEEDED else None
        ),
        error=(
            None
            if outcome is OperationOutcome.SUCCEEDED
            else SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("tool_failed"),
                developer=DeveloperDiagnostic(summary="tool failed"),
                agent_sentence="tool failed",
                details=None,
            )
        ),
    )


def _diagnostic(
    *,
    severity: RuntimeDiagnosticSeverity,
    code: RuntimeDiagnosticCode,
    occurred_at: float,
    summary: str,
    step_id: StepId | None,
    run_id: RunId | None = _RUN_ID,
) -> RuntimeDiagnosticRecord:
    return RuntimeDiagnosticRecord(
        diagnostic_id=f"{code.value}-{occurred_at}",
        severity=severity,
        code=code,
        occurred_at=occurred_at,
        summary=summary,
        context_id=None if run_id is None else _CONTEXT_ID,
        inference_id=None if run_id is None else InferenceAddress(str(run_id)),
        code_run_id=None if step_id is None else str(step_id),
        host_runtime_id=_HOST_RUN,
    )


def _state(
    steps: tuple[StepProjection, ...],
    *,
    operations: NativeOperationState | None = None,
    runs: tuple[RunRecord, ...] = (),
) -> ContextState:
    selected_runs = runs if runs else (_run(_RUN_ID),)
    complete_steps: list[StepProjection] = []
    recorded_runs: list[RunRecord] = []
    next_seq = 0
    for run in selected_runs:
        owned = {
            int(step.seq): step
            for step in steps
            if step.run_id == run.invocation.run_id
        }
        # Step numbers are dense across the conversation: inert completed
        # predecessors preserve sparse diagnostic numbers without contributing
        # attention occurrences.
        predecessors = tuple(
            owned[index]
            if index in owned
            else _step(
                index, terminal=_completed_step_terminal(), run_id=run.invocation.run_id
            ).model_copy(
                update={
                    "step_id": StepId(f"{run.invocation.run_id}:predecessor-{index}"),
                    "execution": None,
                }
            )
            for index in range(next_seq, max(owned, default=next_seq - 1) + 1)
        )
        next_seq += len(predecessors)
        complete_steps.extend(predecessors)
        recorded_runs.append(
            run.model_copy(
                update={"step_ids": tuple(step.step_id for step in predecessors)}
            )
        )
    return upgraded_state(
        ContextState(
            record=_BASE.record,
            communication=_BASE.communication,
            runs=tuple(recorded_runs),
            run_names=tuple(
                RunNameEntry(
                    run_id=run.invocation.run_id,
                    record=RunNameRecord(
                        name=_RUN_NAMES[run.invocation.run_id],
                        source=RunNameSource.AUTO,
                        model_id="attention-fixture-model",
                        usage=UsageMetrics(),
                    ),
                )
                for run in recorded_runs
            ),
            steps=tuple(complete_steps),
            conversation=conversation_of(tuple(complete_steps)),
            operations=NativeOperationState() if operations is None else operations,
        )
    )


@pytest.mark.anyio
async def test_a_failed_call_of_a_failed_code_run_becomes_one_group() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("raised"),
                tool_calls=(_failed_tool("file.show", error="boom"),),
            ),
        )
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert [group.model_dump(mode="json") for group in view] == [
        {
            "kind": "operation_failure",
            "severity": "error",
            "context_id": "long-context",
            "inference_id": "run-0",
            "inference_name": _RUN_NAMES[_RUN_ID],
            "subject": "file.show",
            "summary": "boom",
            "occurrence_count": 1,
            "first_occurred_at": 1.0,
            "last_occurred_at": 1.0,
            "latest_code_run_number": 0,
            "latest_code_run_id": "step-0",
            "unavailable_context_id": None,
            "cause": None,
            "plugins": None,
            "diagnostic_code": None,
            "error_category": None,
            "failure_code": None,
            "provider_code": None,
            "attempts": None,
            "superseded": False,
        }
    ]


@pytest.mark.anyio
async def test_a_failed_inference_states_why_it_stopped() -> None:
    state = _state(
        (_step(0, terminal=_completed_step_terminal()),),
        runs=(
            _run(_RUN_ID, phase=RunPhase.FAILED).model_copy(
                update={
                    "error": RunFailure(
                        category=ErrorCategory.EXECUTION_FAILED,
                        developer=DeveloperDiagnostic(summary="provider refused"),
                        agent_sentence="provider refused",
                        exit_code=1,
                    )
                }
            ),
        ),
    )

    # A released build never listed the Run itself.
    assert not await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    (admission,) = state.code_runs.admissions
    native = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "admissions": (
                        admission.model_copy(
                            update={
                                "origin": admission.origin.model_copy(
                                    update={"run_id": None}
                                )
                            }
                        ),
                    )
                }
            )
        }
    )
    (group,) = await build_attention_view(
        _Runtime(native), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert group.kind is AttentionKind.INFERENCE_ERROR
    assert group.subject == "provider refused"
    assert group.error_category == ErrorCategory.EXECUTION_FAILED.value
    assert group.inference_id == admission.origin.operation_id
    assert group.last_occurred_at == 2.0


@pytest.mark.anyio
async def test_a_released_step_without_a_failed_call_states_its_own_error() -> None:
    state = _state(
        (_step(0, terminal=_failed_step_terminal("raised")),),
        runs=(_run(_RUN_ID, phase=RunPhase.FAILED),),
    )

    (group,) = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert group.kind is AttentionKind.CODE_RUN_ERROR
    assert (group.subject, group.summary) == ("raised", "raised")
    assert group.error_category == ErrorCategory.EXECUTION_FAILED.value
    assert (group.latest_code_run_id, group.last_occurred_at) == ("step-0", 1.0)


@pytest.mark.anyio
async def test_a_completed_step_needs_no_attention() -> None:
    state = _state((_step(0, terminal=_completed_step_terminal()),))

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert view == ()


@pytest.mark.anyio
async def test_completed_step_tool_failures_leave_attention() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_completed_step_terminal(),
                tool_calls=(_failed_tool("file.show", error="no such file"),),
            ),
        )
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert view == ()


@pytest.mark.anyio
async def test_repeated_failures_of_one_tool_collapse_into_one_counted_group() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("missing"),
                tool_calls=(
                    _failed_tool("file.show", error="no such file"),
                    _failed_tool("file.show", error="no such file, again"),
                ),
                settled_at=5.0,
            ),
            _step(
                1,
                terminal=_failed_step_terminal("still missing"),
                tool_calls=(_failed_tool("file.show", error="still missing"),),
                settled_at=9.0,
            ),
        ),
        operations=NativeOperationState(
            operations=(
                _operation(
                    0,
                    name="file.show",
                    outcome=OperationOutcome.FAILED,
                    terminal_at=5.0,
                    raised_by=_failed_tool("file.show", error="no such file"),
                ),
                _operation(
                    1,
                    name="file.show",
                    outcome=OperationOutcome.FAILED,
                    terminal_at=9.0,
                    raised_by=_failed_tool("file.show", error="still missing"),
                ),
            )
        ),
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert len(view) == 1
    group = view[0]
    assert group.kind is AttentionKind.OPERATION_FAILURE
    assert group.subject == "file.show"
    assert group.occurrence_count == 3
    assert group.summary == "still missing"
    assert group.first_occurred_at == 5.0
    assert group.last_occurred_at == 9.0
    assert group.latest_code_run_number == 1


@pytest.mark.anyio
async def test_a_failed_step_with_tool_errors_is_one_tool_group() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("boom"),
                tool_calls=(_failed_tool("file.show", error="no such file"),),
            ),
        )
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert [group.kind for group in view] == [AttentionKind.OPERATION_FAILURE]
    assert view[0].subject == "file.show"
    assert view[0].occurrence_count == 1


@pytest.mark.anyio
async def test_a_succeeded_run_drops_its_failed_step() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("boom"),
                tool_calls=(_failed_tool("file.show", error="boom"),),
            ),
        ),
        runs=(_run(_RUN_ID, phase=RunPhase.SUCCEEDED),),
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert view == ()


@pytest.mark.anyio
async def test_a_later_completed_step_clears_an_earlier_failure() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("boom"),
                tool_calls=(_failed_tool("file.show", error="boom"),),
            ),
            _step(1, terminal=_completed_step_terminal()),
        )
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert view == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "later",
    # A Run that settled succeeded, and a conversation's Run that answered its
    # message and waits for the next one.
    [RunPhase.SUCCEEDED, RunPhase.WAITING],
)
async def test_a_later_succeeded_run_makes_a_failure_history(later: RunPhase) -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("superseded"),
                tool_calls=(_failed_tool("superseded", error="superseded"),),
            ),
            _step(1, terminal=_completed_step_terminal(), run_id=_OTHER_RUN_ID),
            _step(
                2,
                terminal=_failed_step_terminal("outstanding"),
                tool_calls=(_failed_tool("outstanding", error="outstanding"),),
                run_id=_THIRD_RUN_ID,
            ),
        ),
        runs=(
            _run(_RUN_ID),
            _run(_OTHER_RUN_ID, phase=later),
            _run(_THIRD_RUN_ID),
        ),
    )
    diagnostic = _diagnostic(
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.INFERENCE_FAILED,
        occurred_at=1.0,
        summary="inference failed",
        step_id=StepId("step-0"),
    )

    view = await build_attention_view(
        _Runtime(state),
        host_runtime_id=_HOST_RUN,
        diagnostics=(diagnostic,),
        limit=50,
    )

    listed = {(group.kind, group.subject): group.superseded for group in view}
    # The failures before the succeeded Run stay listed and stop counting;
    # the failure after it still counts and lists first.
    assert listed == {
        (AttentionKind.OPERATION_FAILURE, "superseded"): True,
        (AttentionKind.DIAGNOSTIC, "inference.failed"): True,
        (AttentionKind.OPERATION_FAILURE, "outstanding"): False,
    }
    assert view[0].subject == "outstanding"


@pytest.mark.anyio
async def test_two_failing_tools_under_one_run_stay_two_groups() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("tools failed"),
                tool_calls=(
                    _failed_tool("file.show", error="no such file"),
                    _failed_tool("shell.spawn", error="spawn failed"),
                ),
            ),
        ),
        operations=NativeOperationState(
            operations=(
                _operation(
                    0,
                    name="file.show",
                    outcome=OperationOutcome.FAILED,
                    terminal_at=5.0,
                    raised_by=_failed_tool("file.show", error="no such file"),
                ),
            )
        ),
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert sorted(group.subject for group in view) == ["file.show", "shell.spawn"]
    assert all(group.occurrence_count == 1 for group in view)


@pytest.mark.anyio
async def test_a_diagnostic_becomes_a_group_at_the_step_that_recorded_it() -> None:
    state = _state((_step(2, terminal=_completed_step_terminal()),))
    diagnostic = _diagnostic(
        severity=RuntimeDiagnosticSeverity.WARNING,
        code=RuntimeDiagnosticCode.INFERENCE_RETRY,
        occurred_at=12.0,
        summary="retrying after a connect timeout",
        step_id=StepId("step-2"),
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(diagnostic,), limit=50
    )

    assert len(view) == 1
    group = view[0]
    assert group.kind is AttentionKind.DIAGNOSTIC
    assert group.severity is RuntimeDiagnosticSeverity.WARNING
    assert group.subject == RuntimeDiagnosticCode.INFERENCE_RETRY.value
    assert group.summary == "retrying after a connect timeout"
    assert group.latest_code_run_number == 2
    assert group.last_occurred_at == 12.0


@pytest.mark.anyio
async def test_a_run_level_diagnostic_is_stated_without_a_step() -> None:
    state = _state((_step(0, terminal=_completed_step_terminal()),))
    diagnostic = _diagnostic(
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.RUN_CHILD_FAULT,
        occurred_at=3.0,
        summary="RuntimeError: child died",
        step_id=None,
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(diagnostic,), limit=50
    )

    assert len(view) == 1
    assert view[0].latest_code_run_number is None
    assert view[0].inference_id == _RUN_ID
    # The group names the Run, so a reader deciding what to handle reads a
    # name rather than an opaque identity.
    assert view[0].inference_name == _RUN_NAMES[_RUN_ID]


@pytest.mark.anyio
async def test_an_error_diagnostic_on_a_succeeded_run_leaves_attention() -> None:
    state = _state(
        (_step(0, terminal=_completed_step_terminal()),),
        runs=(_run(_RUN_ID, phase=RunPhase.SUCCEEDED),),
    )
    diagnostic = _diagnostic(
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.RUN_CHILD_FAULT,
        occurred_at=3.0,
        summary="RuntimeError: child died",
        step_id=None,
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(diagnostic,), limit=50
    )

    assert view == ()


@pytest.mark.anyio
async def test_a_diagnostic_owned_by_no_known_run_is_still_stated() -> None:
    state = _state((_step(0, terminal=_completed_step_terminal()),))
    diagnostic = _diagnostic(
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.SANDBOX_RESTART,
        occurred_at=4.0,
        summary="sandbox restarted",
        step_id=None,
        run_id=None,
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(diagnostic,), limit=50
    )

    assert len(view) == 1
    assert view[0].context_id is None
    assert view[0].inference_id is None


@pytest.mark.anyio
async def test_groups_are_newest_first_and_bounded_by_the_limit() -> None:
    steps = tuple(
        _step(
            index,
            terminal=_failed_step_terminal("raised"),
            tool_calls=(_failed_tool(f"failure-{index}", error="boom"),),
        )
        for index in range(4)
    )
    state = _state(steps)

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=2
    )

    assert [group.subject for group in view] == ["failure-3", "failure-2"]


@pytest.mark.anyio
async def test_groups_sort_by_when_their_code_run_settled() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("raised"),
                tool_calls=(_failed_tool("later", error="boom"),),
                settled_at=8.0,
            ),
            _step(
                1,
                terminal=_failed_step_terminal("raised"),
                tool_calls=(_failed_tool("earlier", error="boom"),),
                settled_at=2.0,
            ),
        ),
    )

    view = await build_attention_view(
        _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=50
    )

    assert [group.subject for group in view] == ["later", "earlier"]
    assert [group.last_occurred_at for group in view] == [8.0, 2.0]


@pytest.mark.anyio
async def test_narrowing_to_a_run_returns_only_that_runs_groups() -> None:
    state = _state(
        (
            _step(
                0,
                terminal=_failed_step_terminal("raised"),
                tool_calls=(_failed_tool("mine", error="boom"),),
            ),
            _step(
                1,
                terminal=_failed_step_terminal("raised"),
                tool_calls=(_failed_tool("theirs", error="boom"),),
                run_id=_OTHER_RUN_ID,
            ),
        ),
        runs=(_run(_RUN_ID), _run(_OTHER_RUN_ID)),
    )

    view = await build_attention_view(
        _Runtime(state),
        host_runtime_id=_HOST_RUN,
        diagnostics=(),
        limit=50,
        inference_id=InferenceAddress(str(_RUN_ID)),
    )

    assert [group.subject for group in view] == ["mine"]


@pytest.mark.anyio
async def test_a_non_positive_limit_is_rejected_at_the_boundary() -> None:
    state = _state((_step(0, terminal=_completed_step_terminal()),))

    with pytest.raises(ValueError, match="limit must be >= 1"):
        await build_attention_view(
            _Runtime(state), host_runtime_id=_HOST_RUN, diagnostics=(), limit=0
        )


@settings(max_examples=25, deadline=None)
@given(
    failures=st.lists(
        st.tuples(
            st.sampled_from(["file.show", "file.write", "shell.spawn"]),
            st.integers(min_value=0, max_value=5),
        ),
        min_size=1,
        max_size=12,
    )
)
@pytest.mark.anyio
async def test_grouping_preserves_every_occurrence(
    failures: list[tuple[str, int]],
) -> None:
    """Collapsing occurrences may not lose one: the counts must still sum."""
    by_step: dict[int, list[ToolCallRecord]] = {}
    for tool_name, step_index in failures:
        by_step.setdefault(step_index, []).append(
            _failed_tool(tool_name, error=f"{tool_name} failed at {step_index}")
        )
    steps = tuple(
        _step(
            dense_index,
            terminal=_failed_step_terminal(f"failed at {dense_index}"),
            tool_calls=tuple(tool_calls),
        )
        for dense_index, (_step_index, tool_calls) in enumerate(sorted(by_step.items()))
    )

    view = await build_attention_view(
        _Runtime(_state(steps)), host_runtime_id=_HOST_RUN, diagnostics=(), limit=500
    )

    assert sum(group.occurrence_count for group in view) == len(failures)


@pytest.mark.anyio
async def test_a_host_level_diagnostic_counts_only_for_the_host_run_that_recorded_it() -> (
    None
):
    state = _state((_step(0, terminal=_completed_step_terminal()),))
    recorded = {
        run: RuntimeDiagnosticRecord(
            diagnostic_id=f"heartbeat-{run}",
            severity=RuntimeDiagnosticSeverity.ERROR,
            code=RuntimeDiagnosticCode.HOST_HEARTBEAT_OVERDUE,
            occurred_at=5.0,
            summary="heartbeat deadline missed",
            host_runtime_id=run,
        )
        for run in ("application-earlier", _HOST_RUN)
    }

    current = await build_attention_view(
        _Runtime(state),
        host_runtime_id=_HOST_RUN,
        diagnostics=tuple(recorded.values()),
        limit=50,
    )
    without_host = await build_attention_view(
        _Runtime(state),
        host_runtime_id=None,
        diagnostics=tuple(recorded.values()),
        limit=50,
    )

    assert [group.occurrence_count for group in current] == [1]
    assert without_host == ()


@pytest.mark.anyio
async def test_a_residency_failure_counts_until_its_context_opens() -> None:
    state = _state((_step(0, terminal=_completed_step_terminal()),))
    failure = RuntimeDiagnosticRecord(
        diagnostic_id="residency",
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED,
        occurred_at=10.0,
        summary="Context residency could not reconcile (OSError)",
        context_id=_CONTEXT_ID,
        host_runtime_id=_HOST_RUN,
    )

    def read(opened_at: float | None):
        return build_attention_view(
            _Runtime(state),
            host_runtime_id=_HOST_RUN,
            context_opened_at=lambda _context_id: opened_at,
            diagnostics=(failure,),
            limit=50,
        )

    assert len(await read(None)) == 1
    assert len(await read(9.0)) == 1
    assert await read(11.0) == ()
