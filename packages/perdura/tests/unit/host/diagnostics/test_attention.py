"""Behavior of the attention groups the observability page reports.

A CodeRun a released build ran as a Step keeps its error and its calls in an
archive row beside it; each case states that row on a CodeRun the Commands ran.
"""

from __future__ import annotations

import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.histories_on_rows import Instance, WorkedContext, open_worked_context
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.observability import AttentionGroupView, AttentionKind
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.diagnostics.attention import build_attention_view
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunError,
    ArchivedCodeRunStatus,
    ArchivedToolCall,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferenceAdmission
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT, INFERENCE
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import ContextId, InferenceAddress, RunId

pytestmark = pytest.mark.anyio

_HOST_RUN = "application-current"
_RUN_ID = "run-0"
_OTHER_RUN_ID = "run-1"
_THIRD_RUN_ID = "run-2"
_RUN_NAMES = {
    _RUN_ID: "Inspect recorded evidence",
    _OTHER_RUN_ID: "Review remaining evidence",
    _THIRD_RUN_ID: "Recheck the evidence",
}
_START = 100.0


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _Runtime(Instance):
    def require_available(self, context_id: ContextId) -> None:
        return None


@dataclass
class _History:
    """One Context whose Inferences ran Steps, told in the order given."""

    context: WorkedContext
    steps: int = 0

    async def inference(self, identity: str = _RUN_ID) -> InferenceAdmission:
        asked = await self.context.hears(_RUN_NAMES[identity])
        return await self.context.answers(asked, inference_id=identity)

    async def step(
        self,
        inference: InferenceAdmission,
        *,
        error: str | None = None,
        tools: tuple[tuple[str, str], ...] = (),
        settled_at: float | None = None,
    ) -> str:
        """A Step ends, with its own error when it failed and its failed calls."""

        number = self.steps
        self.steps += 1
        name = f"step-{number}"
        ended = _START + number if settled_at is None else settled_at
        self.context.time = ended - 1.5
        await self.context.thinks_and_runs(name, inference, UsageMetrics(), turn=number)
        outcome = CodeRunOutcome.SUCCEEDED if error is None else CodeRunOutcome.FAILED
        archived = ArchivedCodeRun(
            code_run_id=name,
            status=ArchivedCodeRunStatus(outcome.value),
            error=None
            if error is None
            else ArchivedCodeRunError(
                category=ErrorCategory.EXECUTION_FAILED.value, summary=error
            ),
            tool_calls=tuple(
                ArchivedToolCall(
                    key=f"{name}-{index}", name=tool, duration_ms=1.0, error=said
                )
                for index, (tool, said) in enumerate(tools)
            ),
        )
        held = await self.context.store.read(
            lambda rows: rows.get(CODE_RUN_SETTLEMENT, name)
        )
        assert held is not None
        await self.context.store.step(
            lambda tx: tx.put(archived, held.model_copy(update={"outcome": outcome}))
        )
        return name

    async def view(
        self,
        *diagnostics: RuntimeDiagnosticRecord,
        limit: int = 50,
        host_runtime_id: str | None = _HOST_RUN,
        opened_at: float | None = None,
        inference_id: str | None = None,
    ) -> tuple[AttentionGroupView, ...]:
        return await build_attention_view(
            _Runtime(self.context.store),
            host_runtime_id=host_runtime_id,
            context_opened_at=lambda _context_id: opened_at,
            diagnostics=diagnostics,
            limit=limit,
            inference_id=None
            if inference_id is None
            else InferenceAddress(inference_id),
        )


async def _open(path: Path) -> _History:
    return _History(await open_worked_context(path))


@pytest.fixture
async def history(tmp_path: Path) -> AsyncIterator[_History]:
    built = await _open(tmp_path / "work.db")
    yield built
    await built.context.close()


def _diagnostic(
    history: _History,
    *,
    severity: RuntimeDiagnosticSeverity,
    code: RuntimeDiagnosticCode,
    occurred_at: float,
    summary: str,
    step_id: str | None,
    run_id: str | None = _RUN_ID,
) -> RuntimeDiagnosticRecord:
    return RuntimeDiagnosticRecord(
        diagnostic_id=f"{code.value}-{occurred_at}",
        severity=severity,
        code=code,
        occurred_at=occurred_at,
        summary=summary,
        context_id=None if run_id is None else history.context.store.context_id,
        inference_id=None if run_id is None else InferenceAddress(run_id),
        code_run_id=step_id,
        host_runtime_id=_HOST_RUN,
    )


@pytest.mark.anyio
async def test_a_failed_call_of_a_failed_code_run_becomes_one_group(
    history: _History,
) -> None:
    run = await history.inference()
    await history.step(run, error="raised", tools=(("file.show", "boom"),))

    view = await history.view()

    assert [group.model_dump(mode="json") for group in view] == [
        {
            "kind": "operation_failure",
            "severity": "error",
            "context_id": str(history.context.store.context_id),
            "inference_id": _RUN_ID,
            "inference_name": _RUN_NAMES[_RUN_ID],
            "subject": "file.show",
            "summary": "boom",
            "occurrence_count": 1,
            "first_occurred_at": _START,
            "last_occurred_at": _START,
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


async def test_a_failed_inference_states_why_it_stopped(history: _History) -> None:
    run = await history.inference()
    await history.step(run)
    history.context.time = 200.0
    await history.context.fails(
        run,
        RunFailure(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary="provider refused"),
            agent_sentence="provider refused",
            exit_code=1,
        ),
    )
    native = await history.context.store.read(lambda rows: rows.get(INFERENCE, _RUN_ID))
    assert native is not None

    (group,) = await history.view()

    assert group.kind is AttentionKind.INFERENCE_ERROR
    assert group.subject == "provider refused"
    assert group.error_category == ErrorCategory.EXECUTION_FAILED.value
    assert group.inference_id == native.origin.operation_id
    assert group.last_occurred_at is not None
    assert group.last_occurred_at >= 200.0

    # A released build never listed the Run itself.
    released = native.model_copy(
        update={
            "origin": native.origin.model_copy(update={"run_id": RunId("released")})
        }
    )
    await history.context.store.step(lambda tx: tx.put(released))
    assert await history.view() == ()


async def test_a_released_step_without_a_failed_call_states_its_own_error(
    history: _History,
) -> None:
    run = await history.inference()
    await history.step(run, error="raised")

    (group,) = await history.view()

    assert group.kind is AttentionKind.CODE_RUN_ERROR
    assert (group.subject, group.summary) == ("raised", "raised")
    assert group.error_category == ErrorCategory.EXECUTION_FAILED.value
    assert (group.latest_code_run_id, group.last_occurred_at) == ("step-0", _START)


async def test_a_completed_step_needs_no_attention(history: _History) -> None:
    await history.step(await history.inference())

    assert await history.view() == ()


async def test_completed_step_tool_failures_leave_attention(history: _History) -> None:
    run = await history.inference()
    await history.step(run, tools=(("file.show", "no such file"),))

    assert await history.view() == ()


async def test_repeated_failures_of_one_tool_collapse_into_one_counted_group(
    history: _History,
) -> None:
    run = await history.inference()
    await history.step(
        run,
        error="missing",
        tools=(
            ("file.show", "no such file"),
            ("file.show", "no such file, again"),
        ),
        settled_at=105.0,
    )
    await history.step(
        run,
        error="still missing",
        tools=(("file.show", "still missing"),),
        settled_at=109.0,
    )

    (group,) = await history.view()

    assert group.kind is AttentionKind.OPERATION_FAILURE
    assert group.subject == "file.show"
    assert group.occurrence_count == 3
    assert group.summary == "still missing"
    assert group.first_occurred_at == 105.0
    assert group.last_occurred_at == 109.0
    assert group.latest_code_run_number == 1


async def test_a_failed_step_with_tool_errors_is_one_tool_group(
    history: _History,
) -> None:
    run = await history.inference()
    await history.step(run, error="boom", tools=(("file.show", "no such file"),))

    view = await history.view()

    assert [group.kind for group in view] == [AttentionKind.OPERATION_FAILURE]
    assert view[0].subject == "file.show"
    assert view[0].occurrence_count == 1


async def test_a_succeeded_run_drops_its_failed_step(history: _History) -> None:
    run = await history.inference()
    await history.step(run, error="boom", tools=(("file.show", "boom"),))
    await history.context.concludes(run, turn=1)

    assert await history.view() == ()


async def test_a_later_completed_step_clears_an_earlier_failure(
    history: _History,
) -> None:
    run = await history.inference()
    await history.step(run, error="boom", tools=(("file.show", "boom"),))
    await history.step(run)

    assert await history.view() == ()


@pytest.mark.parametrize(
    "answered",
    # A Run that settled succeeded, and a conversation's Run that ran its code
    # and waits for the next message.
    [True, False],
)
async def test_a_later_succeeded_run_makes_a_failure_history(
    history: _History, answered: bool
) -> None:
    first = await history.inference()
    await history.step(first, error="superseded", tools=(("superseded", "x"),))
    await history.context.stops()
    second = await history.inference(_OTHER_RUN_ID)
    await history.step(second)
    if answered:
        await history.context.concludes(second, turn=2)
    else:
        await history.context.stops()
    third = await history.inference(_THIRD_RUN_ID)
    await history.step(third, error="outstanding", tools=(("outstanding", "y"),))
    if not answered:
        # A released build let a Run wait beside a later one: its row stays open.
        await history.context.store.step(lambda tx: tx.put(second))
    diagnostic = _diagnostic(
        history,
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.INFERENCE_FAILED,
        occurred_at=1.0,
        summary="inference failed",
        step_id="step-0",
    )

    view = await history.view(diagnostic)

    listed = {(group.kind, group.subject): group.superseded for group in view}
    # The failures before the succeeded Run stay listed and stop counting;
    # the failure after it still counts and lists first.
    assert listed == {
        (AttentionKind.OPERATION_FAILURE, "superseded"): True,
        (AttentionKind.DIAGNOSTIC, "inference.failed"): True,
        (AttentionKind.OPERATION_FAILURE, "outstanding"): False,
    }
    assert view[0].subject == "outstanding"


async def test_two_failing_tools_under_one_run_stay_two_groups(
    history: _History,
) -> None:
    run = await history.inference()
    await history.step(
        run,
        error="tools failed",
        tools=(("file.show", "no such file"), ("shell.spawn", "spawn failed")),
    )

    view = await history.view()

    assert sorted(group.subject for group in view) == ["file.show", "shell.spawn"]
    assert all(group.occurrence_count == 1 for group in view)


async def test_a_diagnostic_becomes_a_group_at_the_step_that_recorded_it(
    history: _History,
) -> None:
    run = await history.inference()
    for _ in range(3):
        await history.step(run)
    diagnostic = _diagnostic(
        history,
        severity=RuntimeDiagnosticSeverity.WARNING,
        code=RuntimeDiagnosticCode.INFERENCE_RETRY,
        occurred_at=12.0,
        summary="retrying after a connect timeout",
        step_id="step-2",
    )

    (group,) = await history.view(diagnostic)

    assert group.kind is AttentionKind.DIAGNOSTIC
    assert group.severity is RuntimeDiagnosticSeverity.WARNING
    assert group.subject == RuntimeDiagnosticCode.INFERENCE_RETRY.value
    assert group.summary == "retrying after a connect timeout"
    assert group.latest_code_run_number == 2
    assert group.last_occurred_at == 12.0


@pytest.mark.anyio
async def test_a_run_level_diagnostic_is_stated_without_a_step(
    history: _History,
) -> None:
    await history.step(await history.inference())
    diagnostic = _diagnostic(
        history,
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.RUN_CHILD_FAULT,
        occurred_at=3.0,
        summary="RuntimeError: child died",
        step_id=None,
    )

    view = await history.view(diagnostic)

    assert len(view) == 1
    assert view[0].latest_code_run_number is None
    assert view[0].inference_id == _RUN_ID
    # The group names the Run, so a reader deciding what to handle reads a
    # name rather than an opaque identity.
    assert view[0].inference_name == _RUN_NAMES[_RUN_ID]


@pytest.mark.anyio
async def test_an_error_diagnostic_on_a_succeeded_run_leaves_attention(
    history: _History,
) -> None:
    run = await history.inference()
    await history.step(run)
    await history.context.concludes(run, turn=1)
    diagnostic = _diagnostic(
        history,
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.RUN_CHILD_FAULT,
        occurred_at=3.0,
        summary="RuntimeError: child died",
        step_id=None,
    )

    view = await history.view(diagnostic)

    assert view == ()


@pytest.mark.anyio
async def test_a_diagnostic_owned_by_no_known_run_is_still_stated(
    history: _History,
) -> None:
    await history.step(await history.inference())
    diagnostic = _diagnostic(
        history,
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.SANDBOX_RESTART,
        occurred_at=4.0,
        summary="sandbox restarted",
        step_id=None,
        run_id=None,
    )

    view = await history.view(diagnostic)

    assert len(view) == 1
    assert view[0].context_id is None
    assert view[0].inference_id is None


async def test_groups_are_newest_first_and_bounded_by_the_limit(
    history: _History,
) -> None:
    run = await history.inference()
    for index in range(4):
        await history.step(run, error="raised", tools=((f"failure-{index}", "boom"),))

    view = await history.view(limit=2)

    assert [group.subject for group in view] == ["failure-3", "failure-2"]


async def test_groups_sort_by_when_their_code_run_settled(history: _History) -> None:
    run = await history.inference()
    await history.step(
        run, error="raised", tools=(("later", "boom"),), settled_at=108.0
    )
    await history.step(
        run, error="raised", tools=(("earlier", "boom"),), settled_at=102.0
    )

    view = await history.view()

    assert [group.subject for group in view] == ["later", "earlier"]
    assert [group.last_occurred_at for group in view] == [108.0, 102.0]


async def test_narrowing_to_a_run_returns_only_that_runs_groups(
    history: _History,
) -> None:
    mine = await history.inference()
    await history.step(mine, error="raised", tools=(("mine", "boom"),))
    await history.context.stops()
    theirs = await history.inference(_OTHER_RUN_ID)
    await history.step(theirs, error="raised", tools=(("theirs", "boom"),))

    view = await history.view(inference_id=_RUN_ID)

    assert [group.subject for group in view] == ["mine"]


async def test_a_non_positive_limit_is_rejected_at_the_boundary(
    history: _History,
) -> None:
    with pytest.raises(ValueError, match="limit must be >= 1"):
        await history.view(limit=0)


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
    by_step: dict[int, list[tuple[str, str]]] = {}
    for tool_name, step_index in failures:
        by_step.setdefault(step_index, []).append(
            (tool_name, f"{tool_name} failed at {step_index}")
        )
    with tempfile.TemporaryDirectory() as directory:
        history = await _open(Path(directory) / "work.db")
        run = await history.inference()
        for step_index, tools in sorted(by_step.items()):
            await history.step(run, error=f"failed at {step_index}", tools=tuple(tools))
        view = await history.view(limit=500)
        await history.context.close()

    assert sum(group.occurrence_count for group in view) == len(failures)


@pytest.mark.anyio
async def test_a_host_level_diagnostic_counts_only_for_the_host_run_that_recorded_it(
    history: _History,
) -> None:
    await history.step(await history.inference())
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

    current = await history.view(*recorded.values())
    without_host = await history.view(*recorded.values(), host_runtime_id=None)

    assert [group.occurrence_count for group in current] == [1]
    assert without_host == ()


async def test_a_residency_failure_counts_until_its_context_opens(
    history: _History,
) -> None:
    await history.step(await history.inference())
    failure = RuntimeDiagnosticRecord(
        diagnostic_id="residency",
        severity=RuntimeDiagnosticSeverity.ERROR,
        code=RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED,
        occurred_at=10.0,
        summary="Context residency could not reconcile (OSError)",
        context_id=history.context.store.context_id,
        host_runtime_id=_HOST_RUN,
    )

    assert len(await history.view(failure)) == 1
    assert len(await history.view(failure, opened_at=9.0)) == 1
    assert await history.view(failure, opened_at=11.0) == ()
    # A later Host run leaves a Context at rest closed, and had no failure of it.
    assert await history.view(failure, host_runtime_id="application-later") == ()
    assert len(await history.view(failure, host_runtime_id=None)) == 1
