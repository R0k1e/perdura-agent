"""Assemble the previous Step's call result for a Step that continues the Run.

ERROR and CANCELLED end the Run, so a later Step — including one admitted
after restart — observes Mailbox rather than that ended call.
"""

from __future__ import annotations

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_call_result import separate_call_outputs
from perdura.kernel.execution.agent_observation_rendering import CallResult
from perdura.kernel.execution.execution_identity import derive_step_report_message_id
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.execution.step_decision import unexecuted_call_notice
from perdura.kernel.execution.step_report import StepReport, StepReportOutcome
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import MessageId, StepSeq

_CALL_OUTCOMES = {
    StepTerminalKind.COMPLETED: StepReportOutcome.COMPLETED,
    StepTerminalKind.FAILED: StepReportOutcome.FAILED,
}


def answered_call_for_step(
    state: ContextState,
    step: StepProjection,
    *,
    call_step: StepSeq,
    visible_messages: tuple[AgentVisibleMessage, ...],
) -> tuple[tuple[AgentVisibleMessage, ...], CallResult] | None:
    """Mailbox without the answered call's outputs, and that call's result.

    Returns None when the prior Step did not continue the Run.
    """

    source = _prior_step_at(state, step, call_step)
    if source.terminal is None or source.terminal.kind not in _CALL_OUTCOMES:
        return None
    return _call_result(state, step, source=source, visible_messages=visible_messages)


def _prior_step_at(
    state: ContextState, step: StepProjection, index: StepSeq
) -> StepProjection:
    for prior in state.prior_history_steps(before_seq=step.seq, at_or_above=index):
        if prior.seq == index:
            return prior
    raise ValueError(
        "CurrentStateRunDirectiveBuilder: the Step whose call is answered is "
        f"not a prior Step; step_index={int(index)}"
    )


def _call_result(
    state: ContextState,
    step: StepProjection,
    *,
    source: StepProjection,
    visible_messages: tuple[AgentVisibleMessage, ...],
) -> tuple[tuple[AgentVisibleMessage, ...], CallResult]:
    """This Step's Mailbox without the answered call's outputs, and its result.

    The report is found through the Step that made the call: its id derives
    from that Step's terminal, and its committed payload is read from this
    Step's own inbox, or from the committed report of a failed special Step,
    which no inbox holds. A silent completed Step minted none, so its result
    is its outcome alone.
    """

    terminal = source.terminal
    if terminal is None or source.terminal_message_id is None:
        raise ValueError(
            "CurrentStateRunDirectiveBuilder: the Step whose call is answered "
            f"has no terminal; step_id={source.step_id!r}"
        )
    outcome = _CALL_OUTCOMES.get(terminal.kind)
    if outcome is None:
        raise ValueError(
            "CurrentStateRunDirectiveBuilder: an answered call's Step ended "
            f"without continuing its Run; kind={terminal.kind.value!r}"
        )
    report_id = derive_step_report_message_id(source.terminal_message_id)
    mailbox, report_message, shows = separate_call_outputs(
        visible_messages, report_message_id=report_id
    )
    report = (
        StepReport.model_validate(state.inbox.frame(report_id).payload)
        if report_id in step.inbox_message_ids
        or _is_a_failed_special_steps_report(state, source, report_id)
        else None
    )
    decision = state.operations.decision_of(source.step_id)
    notice = (
        unexecuted_call_notice(
            ModelCompletion.model_validate(decision.succeeded_result.value),
            mode=source.mode,
        )
        if decision is not None and decision.outcome is OperationOutcome.SUCCEEDED
        else None
    )
    return mailbox, CallResult(
        step_index=source.seq,
        outcome=outcome,
        report=report,
        completion_notice=notice,
        report_guide=() if report_message is None else report_message.guide,
        shows=shows,
    )


def _is_a_failed_special_steps_report(
    state: ContextState, source: StepProjection, report_id: MessageId
) -> bool:
    """Whether the answered call is a failed Maintenance or Compression Step's.

    Such a Step's report is settled in its own lane when it is minted, so it
    is in no Step's inbox. The Step that replays its call still reads why it
    failed, from the committed report; a completed special Step's report stays
    out, with its receipts.
    """

    terminal = source.terminal
    return (
        source.mode is not StepMode.NORMAL
        and terminal is not None
        and terminal.kind is StepTerminalKind.FAILED
        and state.inbox.has_frame(report_id)
    )


__all__ = ["answered_call_for_step"]
