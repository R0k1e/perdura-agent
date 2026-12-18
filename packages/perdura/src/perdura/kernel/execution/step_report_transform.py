"""The Step report's projection and its one guide contributor.

Both are small because the report is: it carries the Step's own outcome, text
and newly reachable Handle types, and no tool outcome. A tool result remains
its own mailbox item with its own guides,
and so does what the Step wrote: `step.write_receipt` is the one budgeted
observation of that (a-written-effect-comes-back-as-a-receipt).
"""

from __future__ import annotations

import re

from perdura.abi.execution.agent_failure import agent_error_text
from perdura.abi.execution.run_wait_reason import PendingHandleReference
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
    normalize_agent_visible_data,
)
from perdura.abi.tool.documentation_snapshot import render_next_calls_guide
from perdura.kernel.execution.handle_reachability import handle_type_contract_guides
from perdura.kernel.execution.models import (
    StepError,
)
from perdura.kernel.execution.step_failure_guide import (
    STEP_FAILURE_GUIDE_RULE,
    step_failure_guides,
)
from perdura.kernel.execution.step_interruption import (
    projects_effect_uncertainty,
    without_effect_uncertainty_clause,
)
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from pydantic import BaseModel, ConfigDict

STEP_REPORT_CONTRIBUTOR_ID = "step-report-next-call"

STEP_REPORT_GUIDE_RULE = (
    "Runs for step.report. Adds contracts for newly reachable Handle types "
    "only when the catalog has not already disclosed them, case-specific "
    "failure guidance, and factual unread-input, approval-wait or no-progress "
    "notices. "
    f"{STEP_FAILURE_GUIDE_RULE}"
)


# Wording is a draft for the guide-text review: it must state the fact (this Step
# parked with unread items and nothing declared to wake it) and the remedy
# (register the wait or subscription first), and no more.
_PARKED_UNREAD_GUIDE = (
    "This Step ended in await suspend() with {count} unread Mailbox item(s) and "
    "nothing declared that would wake you, so you were resumed to read them. "
    "Before suspending on an event, you can register the wait or "
    "subscription that wakes you."
)

# It states what happened to the call and to the request, and chooses nothing.
_APPROVAL_PARKED_GUIDE = (
    "This Step ended waiting for an approval. The call that needed it did not "
    "run. The approval request is still pending, and its answer wakes you."
)

# It states the facts and the exits the Agent may take.
_NO_PROGRESS_GUIDE = (
    "Steps {first} to {last} brought no new input, changed no state and "
    "observed nothing new; one more such Step ends this execution. "
    "Re-checking something that has not changed observes nothing new. To wait "
    "for it, register a Handle that becomes ready when it changes, then await "
    "suspend(). Otherwise return the result, or raise RunFailed('reason')."
)

# `StepError.location` for an ordinary Agent code failure is
# `f"agent_code:{failed_line}"` (`process_ipc.py`'s "failure" branch); every
# other location -- a kernel refusal, the return-contract rejection location,
# a bare `"agent_code"` with no tracked line -- names no one Python source
# line, so `_failed_line` reads `None` for all of them rather than parsing a
# location that was never a line reference.
_AGENT_CODE_LOCATION = re.compile(r"^agent_code:(\d+)$")


class StepReportProjection(BaseModel):
    """The Agent-visible shape of one Step's receipt.

    MBX-004/MBX-014, ``agent_projections.toml`` invariant 2: carries no
    ``category``, ``location``, ``executed_boundary`` (the fixed sentence now
    lives in the static prompt, commit f22a9cfdc), ``invoked_name``,
    ``referenced_call_targets`` or the ``boundary_refusal`` model itself --
    every one of those is an internal term the Agent cannot act on, or text
    already restated elsewhere. ``mode`` (a ``StepMode`` enum member) is
    likewise dropped: nothing downstream reads it off this projection, and
    MBX-004 forbids an enumeration member with no action attached to it.

    A failure instead states ``failed_line`` (the Agent code line that
    failed, when one is tracked) and ``error_sentence`` (one plain sentence:
    the exception message for an ordinary Python failure, or one sentence per
    holding WorkItem by goal for a refused Task boundary).

    Newly reachable Handle types are not a gist field. The canonical report
    still names them, and the guide reads that field.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_index: int
    outcome: StepReportOutcome
    text: str = ""
    # `None` rather than `False` so the empty-value convention every other
    # optional field already follows (`_rendered_data`/`_is_empty` in
    # `agent_prompt_rendering.py`) drops it when the Step's display was not
    # truncated, without widening that shared filter to treat every falsy
    # bool across every message as absent.
    text_truncated: bool | None = None
    unshown_structured_inputs: tuple[str, ...] = ()
    failed_line: int | None = None
    error_sentence: str | None = None
    # The Handle whose get() was not ready when it ended this Step, by the
    # type and operation id its [Handles] row and later handle.ready show.
    parked_on_not_ready_handle: PendingHandleReference | None = None
    # Present when the Step ended because a call of its own was still waiting
    # for an approval; that call did not run.
    waiting_for_approval: bool | None = None


class StepReportPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        report = _report(message, location="task.step_report.projection")
        snapshot = context.tool_docs_snapshot
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(
                step_report_projection(
                    report,
                    project_effect_uncertainty=projects_effect_uncertainty(
                        None if snapshot is None else snapshot.withdrawn_modules
                    ),
                )
            )
        )


def step_report_projection(
    report: StepReport,
    *,
    project_effect_uncertainty: bool = True,
) -> StepReportProjection:
    """The one Agent-visible reading of a report, for its Mailbox item and
    for the call result that carries it when its call is replayed."""

    error = report.error
    return StepReportProjection(
        step_index=int(report.index),
        outcome=report.outcome,
        text=report.text_output,
        text_truncated=True if report.text_truncated else None,
        unshown_structured_inputs=report.unshown_structured_inputs,
        failed_line=_failed_line(error.location) if error is not None else None,
        error_sentence=_projected_error_sentence(
            error,
            project_effect_uncertainty=project_effect_uncertainty,
        ),
        parked_on_not_ready_handle=None,
        waiting_for_approval=True if report.parked_for_approval else None,
    )


def _failed_line(location: str) -> int | None:
    match = _AGENT_CODE_LOCATION.fullmatch(location)
    return int(match.group(1)) if match is not None else None


def _projected_error_sentence(
    error: StepError | None, *, project_effect_uncertainty: bool
) -> str | None:
    if error is None:
        return None
    sentence = _error_sentence(error)
    if sentence is None or project_effect_uncertainty:
        return sentence
    return without_effect_uncertainty_clause(sentence)


def _error_sentence(error: StepError) -> str | None:
    """Keep the failure's stated reason visible beside its failed line.

    This result stays readable even when the separate tool-result record is
    omitted; the producer's agent sentence remains the one text authority.
    """

    return agent_error_text(error, stated_by_row=False)


def step_report_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Every next call this Step's own receipt already determines."""

    if message.meta.name != STEP_REPORT:
        return ()
    report = _report(message, location="task.step_report.guide")
    guides: list[str] = []
    for handle_type in report.handles_now_reachable:
        guides.extend(handle_type_contract_guides(handle_type, context))
    if report.error is not None:
        guides.extend(step_failure_guides(report.error, context))
    if report.unshown_structured_inputs:
        # G6 (MBX-015): the file list itself is now a field of the body
        # (`unshown_structured_inputs` above), so the guide states the
        # reason once and names show once, rather than repeating the
        # file names here too.
        guides.extend(
            render_next_calls_guide(
                context.tool_docs_snapshot,
                "This report's unshown_structured_inputs names files your code "
                "parsed without showing a sample. You can show a sample to inspect "
                "the content before relying on its shape.",
                ("show",),
            )
        )
    if report.discarded_variable is not None:
        guides.append(
            f"The final expression {report.discarded_variable!r} was evaluated and "
            "its value discarded. This Step did not return. If the goal is complete, "
            "use a finishing return matching this Context's return shape."
        )
    if report.unread_at_park:
        guides.append(_PARKED_UNREAD_GUIDE.format(count=report.unread_at_park))
    if report.parked_for_approval:
        guides.append(_APPROVAL_PARKED_GUIDE)
    if report.no_progress_since is not None:
        guides.append(
            _NO_PROGRESS_GUIDE.format(
                first=int(report.no_progress_since), last=int(report.index)
            )
        )
    return tuple(guides)


def step_report_guide_contribution() -> MessageGuideContribution:
    return MessageGuideContribution(
        target=STEP_REPORT,
        contributor_id=STEP_REPORT_CONTRIBUTOR_ID,
        contributor=step_report_guide,
        injection_rule=STEP_REPORT_GUIDE_RULE,
    )


def _report(message: Message, *, location: str) -> StepReport:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=StepReport,
        location=location,
    )


__all__ = [
    "STEP_REPORT_CONTRIBUTOR_ID",
    "STEP_REPORT_GUIDE_RULE",
    "StepReportPresentation",
    "StepReportProjection",
    "step_report_guide",
    "step_report_guide_contribution",
    "step_report_projection",
]
