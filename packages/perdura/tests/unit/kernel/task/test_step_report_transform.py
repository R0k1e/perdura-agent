from __future__ import annotations

from perdura.abi.execution.canonical_code import (
    ReturnNotTaken,
    ReturnNotTakenReason,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
)
from perdura.kernel.execution.return_not_taken import (
    return_not_taken_sentence,
    return_not_taken_summary,
)
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.execution.step_report_transform import (
    StepReportPresentation,
    step_report_guide,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("context-under-test")
_RUN_ID = RunId("run-under-test")
_STEP_ID = StepId("step-under-test")


def _report_message(*, error: StepError) -> Message:
    report = StepReport(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=_STEP_ID,
        index=StepSeq(0),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=error,
    )
    return Message(
        meta=MessageMeta(
            id=MessageId("step-report-1"),
            name=STEP_REPORT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:step-report-transform"),
            ),
            at=OccurredAt(1.0),
        ),
        data=report,
    )


_STATED_SENTENCE = 'wait() needs a started WorkItem; "ship it" is already completed.'
_STATED_SUMMARY = (
    "Line 3: await work.wait(cel_condition='message.meta.name == \"reply\"')\n"
    "OperationFailed: developer text with work_item_id='work:0011'"
)


def _stated_error() -> StepError:
    return StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary=_STATED_SUMMARY),
        agent_sentence=_STATED_SENTENCE,
        location="agent_code:3",
        expected=True,
        stated_by_tool_result=True,
    )


def test_a_failure_its_tool_result_stated_carries_its_line_and_not_its_sentence() -> (
    None
):
    """EXPFAIL-ONCE-001: the row is the one place an expected failure is stated."""
    projected = StepReportPresentation()(
        _report_message(error=_stated_error()), AgentViewContext()
    )

    assert projected.data["outcome"] == "failed"
    assert projected.data["failed_line"] == 3
    assert projected.data["error_sentence"] == _stated_error().agent_sentence


def test_a_report_one_step_short_of_the_no_progress_limit_adds_one_guide() -> None:
    """NOPROG-005: the report that carries `no_progress_since` is guided once
    more than the same report without it."""
    plain = _report_message(error=_stated_error())
    warned_report = plain.data.model_copy(update={"no_progress_since": StepSeq(0)})
    warned = plain.model_copy(update={"data": warned_report})

    assert len(step_report_guide(warned, AgentViewContext())) == (
        len(step_report_guide(plain, AgentViewContext())) + 1
    )


def test_an_expected_failure_no_row_states_is_worded_as_its_one_sentence() -> None:
    """An expected failure raised outside a visible invocation has no row; the
    report is its only statement, and states the sentence, not the stack-like text."""
    unreported = _stated_error().model_copy(update={"stated_by_tool_result": False})

    projected = StepReportPresentation()(
        _report_message(error=unreported), AgentViewContext()
    )

    assert projected.data["error_sentence"] == _STATED_SENTENCE


def test_an_unexpected_failure_states_its_sentence_not_its_developer_text() -> None:
    """EXPFAIL-ONCE-002: no row states it, so the report states its sentence."""
    unstated = _stated_error().model_copy(
        update={"stated_by_tool_result": False, "expected": False}
    )

    projected = StepReportPresentation()(
        _report_message(error=unstated), AgentViewContext()
    )

    assert projected.data["error_sentence"] == _STATED_SENTENCE
    assert _STATED_SUMMARY not in projected.data["error_sentence"]


def test_the_agent_visible_gist_does_not_list_handles_now_reachable() -> None:
    report = StepReport(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=_STEP_ID,
        index=StepSeq(1),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.COMPLETED,
        text_output="bound",
        handles_now_reachable=("WidgetHandle",),
    )
    message = Message(
        meta=MessageMeta(
            id=MessageId("step-report-reachable"),
            name=STEP_REPORT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:step-report-transform"),
            ),
            at=OccurredAt(1.0),
        ),
        data=report,
    )

    StepReportPresentation()(message, AgentViewContext())

    assert report.handles_now_reachable == ("WidgetHandle",)


def test_a_return_that_was_not_taken_is_stated_once_with_its_line() -> None:
    """The failure reaches the Agent through the existing channel: outcome, line, sentence."""
    sentence = return_not_taken_sentence(
        line=4,
        not_taken=ReturnNotTaken(reason=ReturnNotTakenReason.UNREAD_OUTPUT),
        value_row_minted=True,
    )
    error = StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(
            summary=return_not_taken_summary(4, ReturnNotTakenReason.UNREAD_OUTPUT)
        ),
        agent_sentence=sentence,
        location="agent_code:4",
        expected=True,
    )

    projected = StepReportPresentation()(
        _report_message(error=error), AgentViewContext()
    )

    assert projected.data["outcome"] == "failed"
    assert projected.data["failed_line"] == 4
    assert projected.data["error_sentence"] == sentence
