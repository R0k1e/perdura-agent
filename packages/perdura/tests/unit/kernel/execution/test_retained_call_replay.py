"""A retained Step replays its call (a-retained-step-replays-its-call).

The renderer matrix behind RTC-001..RTC-004, RTC-006, RTC-007 and RTC-010..012:
which retained turns replay their call, what a call result states, where it
travels, and what the size readers count. Every answered rendering is compared
with the base path's rendering of the same Steps.
"""

from __future__ import annotations

from helpers.long_context_history import LONG_CONTEXT_ID
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    MediaRefBlock,
)
from perdura.kernel.execution.agent_observation_rendering import (
    CallResult,
    render_call_result,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
)
from perdura.kernel.execution.step_report import StepReport, StepReportOutcome
from perdura.primitive.identities import (
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)


def _show(text: str, media: tuple[MediaRefBlock, ...]) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(f"show-{text}"),
            name=parse_message_name("observation.show"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:replay"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": text, "offset": 0, "limit": 100, "total": len(text)},
        guide=(),
        media=media,
    )


def test_a_call_result_states_its_sections_in_one_fixed_order() -> None:
    """RTC-010: outcome; failed line and error; stdout; each show with its
    media; Handles now reachable; unshown structured inputs; park note; then
    the report's own guide."""

    image = MediaRefBlock(
        resource_id="resource:shown",
        path="/workdir/chart.png",
        filename="chart.png",
        media_type="image/png",
        sha256="a" * 64,
        source_path="/workdir/chart.png",
    )
    report = StepReport(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        step_id=StepId("step-4"),
        index=StepSeq(4),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(
                summary="Line 3: x[9]\nIndexError: list index out of range"
            ),
            agent_sentence="Line 3: x[9]\nIndexError: list index out of range",
            location="agent_code:3",
        ),
        text_output="partial\n",
        handles_now_reachable=("FileHandle",),
        unshown_structured_inputs=("data/rows.csv",),
        unread_at_park=2,
    )
    rendering = render_call_result(
        CallResult(
            step_index=StepSeq(4),
            outcome=StepReportOutcome.FAILED,
            report=report,
            report_guide=("Fix the index before retrying.",),
            shows=(_show("chart drawn", (image,)),),
        )
    )

    assert rendering.text.split("\n") == [
        "[Result] Step=4",
        "outcome: failed",
        "failed line: 3",
        "error: Line 3: x[9]",
        "IndexError: list index out of range",
        "",
        "[stdout]",
        "partial",
        "",
        "",
        "[show] offset 0-11 of 11",
        "chart drawn",
        "",
        "handles now reachable: FileHandle",
        "unshown structured inputs: data/rows.csv",
        "unread at park: 2",
        "# guide",
        "Fix the index before retrying.",
    ]
    assert [segment.media for segment in rendering.items] == [(), (), (image,), ()]


def test_a_recorded_return_that_was_not_taken_reads_as_partial() -> None:
    """A Step recorded before every return was taken replays as partial.

    The replayed lead says the prefix stands. The stored outcome stays failed.
    """

    sentence = (
        "Return not taken at line 6: rows was bound in this Step; "
        "read it, then return it."
    )
    report = StepReport(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        step_id=StepId("step-4"),
        index=StepSeq(4),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(
                summary="line 6: return not taken: name from this Step"
            ),
            agent_sentence=sentence,
            location="agent_code:6",
            expected=True,
            return_not_taken=True,
        ),
    )
    rendering = render_call_result(
        CallResult(
            step_index=StepSeq(4),
            outcome=StepReportOutcome.FAILED,
            report=report,
        )
    )

    assert rendering.text.startswith(
        "[Result] Step=4\n"
        "outcome: partial\n"
        "at line: 6\n"
        "error: Return not taken at line 6:"
    )
    assert sentence in rendering.text
    assert report.outcome is StepReportOutcome.FAILED
    failed_line_label = "failed line:"
    assert failed_line_label not in rendering.text


def test_an_expected_failure_that_is_not_a_missed_return_still_reads_as_failed() -> (
    None
):
    """The partial lead is the return-not-taken prefix, not every expected error."""

    sentence = (
        'wait() needs a started WorkItem; "ship the report" is already completed.'
    )
    report = StepReport(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        step_id=StepId("step-4"),
        index=StepSeq(4),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary=sentence),
            agent_sentence=sentence,
            location="agent_code:2",
            expected=True,
        ),
    )
    rendering = render_call_result(
        CallResult(
            step_index=StepSeq(4),
            outcome=StepReportOutcome.FAILED,
            report=report,
        )
    )

    assert rendering.text.startswith(
        f"[Result] Step=4\noutcome: failed\nfailed line: 2\nerror: {sentence}"
    )
    assert report.outcome is StepReportOutcome.FAILED
