"""One Step's receipt: what it did, minted once at its exit.

The pipeline is one canonical Message to zero or one mailbox item and there is
no grouping stage, so a Step's receipt can
only become one item by being minted as one fact. `decide_record_step_exit`
already mints this Step's terminal fact, its execution record and its newly
reachable Handle types from one already-committed state, so it is where the
merge belongs.

Nothing here recomputes a sibling rule: the Handle-type set is read off the
Messages this same batch commits, so `perdura.kernel.execution.handle_reachability`
keeps its one authority.

What this Step wrote is deliberately not merged here either. It is its own
item, `step.write_receipt`, minted by
`perdura.kernel.execution.step_write_receipt_budget` in this same batch: the
receipt superseded the per-write `step.write_diff_projected` this report used
to read, and it carries a bounded, budgeted observation of every changed path
-- created files and shell writes included -- which is a whole rendering of
its own rather than a field
(a-written-effect-comes-back-as-a-receipt, RECEIPT-001/002). Restating it here
would state the same consequence twice and put a budgeted rendering inside an
unbudgeted one.

A tool outcome is deliberately not one of the facts merged here. Every
`SyscallResult.value` has a shape of its own -- its "keys vary by syscall", as
that field says itself -- so many outcomes could only share one item by giving
up the returned values, and the returned value is the whole reason a receipt
the runtime writes is worth having. `plugin.<name>.tool_result` therefore
stays its own item, owned by `a-tool-result-belongs-to-the-task-that-called-it`.
"""

from __future__ import annotations

import ast
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from perdura.abi.execution.run_wait_reason import RunWaitReasonKind
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationOutcome, OperationState
from perdura.abi.execution.workdir_snapshot import workdir_relative_path
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    OwnRunAudience,
    ProducingStepLane,
    WakeWhen,
)
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.observation_render import failure_boundary_statement
from perdura.kernel.execution.run_operation_facts import run_operation_facts
from perdura.kernel.execution.step_decision import (
    unexecuted_call_notice,
)
from perdura.kernel.execution.step_report_body import (
    STEP_REPORT,
    StepReport,
    StepReportBody,
    StepReportOutcome,
)
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunFail,
    RunReturn,
    RunWait,
)
from perdura.primitive.identities import (
    StepSeq,
)

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


def step_report_wakes_its_run(report: StepReport) -> bool:
    """Whether one report wakes the Task it describes.

    The single answer both the visibility declaration below and the Step's own
    idle observation read, so the two cannot disagree. A Step that parked
    chose to wait: what it printed is read on the wake it waits for, and only
    its failure or the unread deliveries nothing else would wake it for end
    the park.
    """

    return (
        report.outcome is not StepReportOutcome.COMPLETED
        or report.unread_at_park > 0
        or (
            not report.parked
            and (
                report.completion_notice is not None
                or bool(report.text_output)
                or report.text_truncated
            )
        )
    )


def _report_is_not_a_completion(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    del context
    return step_report_wakes_its_run(
        require_closed_frozen_model_instance(
            message.data,
            model_type=StepReport,
            location="task.step_report.wake",
        )
    )


STEP_REPORT_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeWhen(
        condition=MessageVisibilityCondition(
            predicate=_report_is_not_a_completion,
            rule=(
                "Wakes the report's own Task for a non-completed Step, when "
                "a Step that did not park produced stdout observation text, "
                "or when the Step parked its Task leaving deliveries unread "
                "with no declared waker. A successful silent completion, and "
                "the output of a Step that parked, remain context for the "
                "next Step the Task runs."
            ),
        )
    ),
    # The report belongs to the lane of the Step that produced it, which keeps
    # a special Step's report out of the NORMAL lane; that special Step's exit
    # settles it there (task_inbox_lane.settle_special_step_output).
    lane=ProducingStepLane(step_field="step_id"),
)


def step_report_message_definition(reducer: MessageReducer) -> MessageDefinition:
    return MessageDefinition(
        name=STEP_REPORT,
        scope=MessageScope.CONTEXT,
        payload=StepReport,
        schema_version=context_message_version(STEP_REPORT),
        migration_chain=CONTEXT_MESSAGE_MIGRATIONS.get(STEP_REPORT),
        reducer=reducer,
    )


def build_step_report(
    command: RecordStepExit,
    state: ContextState,
    *,
    first_reachable: tuple[str, ...],
    unread_at_park: int = 0,
    no_progress_since: StepSeq | None = None,
) -> StepReportBody | None:
    """Mint a bounded report from the actual Step and its execution evidence."""
    if isinstance(command.transition, (RunFail, RunReturn)):
        return None
    step = state.step(command.step_id)
    operations = state.operations
    unshown_structured_inputs = _unshown_structured_inputs(command, operations)
    outcome = (
        StepReportOutcome.COMPLETED
        if command.terminal.kind is StepTerminalKind.COMPLETED
        else StepReportOutcome.FAILED
    )
    error = command.terminal.error
    # The bounded display the execution record already holds, taken rather than
    # re-rendered. OBSERVATION_TEXT_CHAR_LIMIT was always the
    # declared bound on how much of a Step's output an Agent sees; this path
    # computed `text_truncated` against it and then carried the whole source
    # anyway. A Step's report is the next Step's mailbox item, so carrying the
    # source here put Step n's entire output inside Step n+1's prompt snapshot,
    # its inbox frame and its operation record -- which is how one Step's
    # output came to contain the previous one whole. Re-rendering the display
    # would be worse than redundant: a second pass over an already-bounded
    # string omits nothing, so `text_truncated` would report False for a Step
    # whose output really was truncated.
    if command.execution is not None:
        output = command.execution.text_output
        text_output = output.display
        text_truncated = output.omitted_characters > 0
    else:
        # A decision failure with no execution record carries unexecuted_output:
        # the salvaged output-limit prefix, or the item-ceiling message texts.
        # That text is the report, whole, because this exit publishes no body file.
        text_output = command.unexecuted_output
        text_truncated = False
    completion_notice = None
    decision = state.operations.decision_of(command.step_id)
    if decision is not None and decision.outcome is OperationOutcome.SUCCEEDED:
        completion = ModelCompletion.model_validate(decision.succeeded_result.value)
        completion_notice = unexecuted_call_notice(completion, mode=step.mode)
    report = StepReportBody(
        index=step.seq,
        mode=step.mode,
        outcome=outcome,
        completion_notice=completion_notice,
        error=error,
        executed_boundary=(
            failure_boundary_statement(failure_location=error.location)
            if error is not None
            else None
        ),
        text_output=text_output,
        text_truncated=text_truncated,
        assert_executed=(
            command.execution is not None and command.execution.assert_executed
        ),
        discarded_variable=(
            _discarded_variable(command) if step.mode is StepMode.NORMAL else None
        ),
        unshown_structured_inputs=unshown_structured_inputs,
        unread_at_park=unread_at_park,
        no_progress_since=no_progress_since,
        parked=isinstance(command.transition, RunWait),
        parked_for_approval=(
            isinstance(command.transition, RunWait)
            and command.transition.reason is not None
            and command.transition.reason.kind is RunWaitReasonKind.APPROVAL_PENDING
        ),
    )
    if not _carries_anything(report, first_reachable=first_reachable):
        # SILENT-STEP-001. A Step that produced no text, reached no new
        # Handle type and completed has nothing to report, and reporting it
        # would be a regression rather than a merge: today
        # `step.execution_recorded` is admitted only for a non-empty
        # `text_output`, so such a Step already produces no mailbox item, and
        # the item this fact replaces has to keep that property. A Step that
        # only wrote files is not silent to its Task: its `step.write_receipt`
        # is minted in this same batch.
        # A Step that parks its Task leaving deliveries unread with no declared
        # waker is not silent: `unread_at_park` is what resumes the Task, so
        # `_carries_anything` counts it and this floor does not swallow it.
        return None
    return report


def _discarded_variable(command: RecordStepExit) -> str | None:
    """Project the final expression only from a normally completed execution."""
    if (
        command.execution is None
        or command.terminal.kind is not StepTerminalKind.COMPLETED
        or not isinstance(command.transition, RunContinue)
    ):
        return None
    tree = ast.parse(command.execution.canonical_code)
    if not tree.body:
        return None
    final_statement = tree.body[-1]
    if isinstance(final_statement, ast.Expr) and isinstance(
        final_statement.value, ast.Name
    ):
        return final_statement.value.id
    return None


def _carries_anything(
    report: StepReportBody, *, first_reachable: tuple[str, ...]
) -> bool:
    return bool(
        report.text_output
        or first_reachable
        or report.assert_executed
        or report.discarded_variable is not None
        or report.unshown_structured_inputs
        or report.unread_at_park > 0
        or report.no_progress_since is not None
        or report.parked_on_not_ready_handle is not None
        or report.parked_for_approval
        or report.outcome is not StepReportOutcome.COMPLETED
    )


STRUCTURED_INPUT_SUFFIXES = frozenset(
    {".json", ".jsonl", ".yaml", ".yml", ".toml", ".csv", ".tsv", ".xml"}
)
UNSHOWN_STRUCTURED_INPUT_LIMIT = 5


def _unshown_structured_inputs(
    command: RecordStepExit,
    operations: OperationState,
) -> tuple[str, ...]:
    """Structured files this Step's code read that the Task never showed or wrote."""

    facts = run_operation_facts(operations)
    written_now = {capture.path for capture in command.captured_file_writes}
    unshown: list[str] = []
    for capture in command.captured_file_reads:
        path = capture.path
        if (
            PurePosixPath(path).suffix.lower() not in STRUCTURED_INPUT_SUFFIXES
            or (command.run_id, path) in facts.shown
            or (command.run_id, path) in facts.written
            or path in written_now
            or path in unshown
        ):
            continue
        unshown.append(path)
    root = command.workdir_delta.root
    return tuple(workdir_relative_path(root, path) or path for path in unshown)


__all__ = [
    "STEP_REPORT",
    "STEP_REPORT_VISIBILITY",
    "StepReport",
    "StepReportOutcome",
    "build_step_report",
    "step_report_message_definition",
]
