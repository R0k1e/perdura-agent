"""One Step's receipt: what it did, minted once at its exit.

The pipeline is one canonical Message to zero or one mailbox item and there is
no grouping stage, so a Step's receipt can only become one item by being minted
as one fact. `decide_record_step_exit` mints this Step's terminal fact from one
already-committed state, so it is where the merge belongs.

What a Step wrote or checked is not merged here. A Step-era store keeps those
as their own recorded items, `step.write_receipt` and `step.check_receipt`; no
exit decided now mints either.

A tool outcome is deliberately not one of the facts merged here. Every
`SyscallResult.value` has a shape of its own -- its "keys vary by syscall", as
that field says itself -- so many outcomes could only share one item by giving
up the returned values, and the returned value is the whole reason a receipt
the runtime writes is worth having. `plugin.<name>.tool_result` therefore
stays its own item, owned by `a-tool-result-belongs-to-the-task-that-called-it`.
"""

from __future__ import annotations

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
    WakeWhen,
)
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.execution.step_report_body import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)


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
    inbox=False,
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


__all__ = [
    "STEP_REPORT",
    "STEP_REPORT_VISIBILITY",
    "StepReport",
    "StepReportOutcome",
    "step_report_message_definition",
]
