"""What a released build recorded of a Step's report is still read as it was."""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_message_registry
from helpers.runtime_context import runtime_context
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_report_body import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ValidationError

_EVIDENCE = pytest.mark.parametrize("evidence", [None, False, True, "invalid-boolean"])


def _step() -> StepProjection:
    """One recorded Step whose code asserted something."""

    context_id = ContextId("context-1")
    run_id = RunId("run-0")
    step_id = StepId("run-0:step-0")
    return StepProjection(
        step_id=step_id,
        context_id=context_id,
        run_id=run_id,
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("step-started"),
        started_at=OccurredAt(1),
        inbox_message_ids=(),
        execution=StepExecutionRecord(
            canonical_code="step_0()",
            intent_summary="Advance the run",
            runtime_context=runtime_context(
                context_id=context_id, run_id=run_id, step_id=step_id
            ),
            execution_result=StepOutput(value=None),
            text_output="output",
            execution_ms=12.5,
            tool_calls=(),
            assert_executed=True,
        ),
        terminal_message_id=MessageId("step-terminal"),
        terminal_at=OccurredAt(2),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=StepOutput(value=None),
            error=None,
        ),
    )


def _report(step: StepProjection) -> StepReport:
    return StepReport(
        context_id=step.context_id,
        run_id=step.run_id,
        step_id=step.step_id,
        index=step.seq,
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.COMPLETED,
        text_output="observed",
        assert_executed=True,
        discarded_variable="answer",
    )


def _exit(step: StepProjection) -> StepExitRecorded:
    return StepExitRecorded(
        context_id=step.context_id,
        run_id=step.run_id,
        step_id=step.step_id,
        attempt=step.attempt,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=StepOutput(value=None),
            error=None,
        ),
        execution=step.execution,
        transition=RunContinue(),
        phase=RunPhase.RUNNING,
    )


def _state_evidence(target: dict[str, object], evidence: bool | str | None) -> None:
    if evidence is None:
        del target["assert_executed"]
    else:
        target["assert_executed"] = evidence


def _decoded(name: MessageName, recorded: dict[str, object]) -> BaseModel:
    definition = context_message_registry().resolve_current(name)
    return definition.decode_payload(recorded, from_version=definition.schema_version)


@_EVIDENCE
def test_a_recorded_assertion_is_read_from_the_report(
    evidence: bool | str | None,
) -> None:
    recorded = _report(_step()).model_dump(mode="json")
    _state_evidence(recorded, evidence)
    if isinstance(evidence, str):
        with pytest.raises(ValidationError):
            _decoded(STEP_REPORT, recorded)
        return

    report = _decoded(STEP_REPORT, recorded)

    assert isinstance(report, StepReport)
    assert report.assert_executed is (evidence is True)


@_EVIDENCE
def test_a_recorded_assertion_is_read_from_the_step_exit(
    evidence: bool | str | None,
) -> None:
    recorded = _exit(_step()).model_dump(mode="json")
    _state_evidence(recorded["execution"], evidence)
    if isinstance(evidence, str):
        with pytest.raises(ValidationError):
            _decoded(STEP_EXIT_RECORDED, recorded)
        return

    ended = _decoded(STEP_EXIT_RECORDED, recorded)

    assert isinstance(ended, StepExitRecorded)
    assert ended.execution is not None
    assert ended.execution.assert_executed is (evidence is True)


def test_a_report_recorded_before_discarded_variables_is_read() -> None:
    recorded = _report(_step()).model_dump(mode="json")
    del recorded["discarded_variable"]

    report = _decoded(STEP_REPORT, recorded)

    assert isinstance(report, StepReport)
    assert report.discarded_variable is None
    assert report.text_output == "observed"
