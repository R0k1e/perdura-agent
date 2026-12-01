"""The Step report states a runtime failure without its developer text.

FAILURE-EXIT-GUARDED and TOP-FAILURES-STATED: a failure the runtime raised
outside the Agent's code is given the generic sentence where its error is
built, and the report states that sentence, never the developer text beside
it; an exception in the Agent's own code keeps its line, type and message.
"""

from __future__ import annotations

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.execution.models import ErrorCategory, StepError
from perdura.kernel.execution.step_report import StepReport, StepReportOutcome
from perdura.kernel.execution.step_report_transform import step_report_projection
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq


def _sentence(error: StepError) -> str | None:
    report = StepReport(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        step_id=StepId("step-1"),
        index=StepSeq(1),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=error,
    )
    return step_report_projection(report).error_sentence


def test_a_runtime_failure_with_developer_text_states_the_generic_sentence() -> None:
    developer_text = "[committed_step.execute] store refused; operation_id='op-1'"
    sentence = _sentence(
        StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary=developer_text),
            agent_sentence=stated_text_sentence(
                None,
                developer_text,
                FailureClause.DID_NOT_COMPLETE,
                subject="This Step",
            ),
            location="CommittedStepExecutor.execute.dispatch",
        )
    )

    assert sentence is not None
    assert "committed_step" not in sentence
    assert "op-1" not in sentence


def test_an_exception_in_the_agents_own_code_keeps_its_line_and_type() -> None:
    summary = "Line 2: data['k']\nKeyError: 'k'; actual_type='dict'"

    assert (
        _sentence(
            StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=summary,
                location="agent_code:2",
            )
        )
        == summary
    )
