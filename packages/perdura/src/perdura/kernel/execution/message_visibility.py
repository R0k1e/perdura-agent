"""Who each canonical Task and Step fact is for.

One declaration per registered name, stated beside the presentations that
carry them. Every value is data: the generic resolver in
`kernel/job/task_inbox_projection` is what reads them.
"""

from __future__ import annotations

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message_visibility import (
    FixedLane,
    MessageVisibility,
    NoRunAudience,
    OwnRunAudience,
    ProducingStepLane,
    WakeNever,
)

_JOB_SUMMARY_ONLY = (
    "A Task or Step lifecycle fact is the actor's own execution trace: the "
    "Agent reads it through code history and step context, never as mailbox "
    "input. The registration exists for the Job-scope reader that does "
    "consume it, GlanceUseCases' opening summary."
)

_STEP_ERRORED_REASON = (
    "An errored Step terminates its own Task in the same committed batch -- "
    "with task.failed, or with task.cancelled when the Task had already "
    "entered CANCELLING -- so no later Step of that Task exists to read it. "
    "The registration exists for GlanceUseCases' opening summary."
)

_RECEIPT_IS_THE_REPORT = (
    "A Step's receipt reaches its Task once, as the step.report minted at "
    "that Step's exit, which carries this fact as one of its own fields or "
    "rows. A second delivery would state the same consequence twice, in two "
    "framings. The registration exists "
    "for the Job-scope reader that still consumes it, GlanceUseCases' "
    "opening summary."
)

_STEP_CANCELLED_REASON = (
    "A cancelled Step terminates its own Task in the same committed batch: "
    "decide_cancel_task is the sole minter of step.cancelled and returns it "
    "beside that Task's own task.cancelled, so no later Step of that Task "
    "exists to read it -- the same invariant step.errored carries. The "
    "registration exists for GlanceUseCases' opening summary."
)


RUN_LIFECYCLE_VISIBILITY = MessageVisibility(
    audience=NoRunAudience(reason=_JOB_SUMMARY_ONLY),
    wake=WakeNever(),
)

RUN_FAILURE_VISIBILITY = MessageVisibility(
    audience=NoRunAudience(reason=_JOB_SUMMARY_ONLY),
    wake=WakeNever(),
)

STEP_COMPLETED_VISIBILITY = MessageVisibility(
    audience=NoRunAudience(reason=_JOB_SUMMARY_ONLY),
    wake=WakeNever(),
)

STEP_ERRORED_VISIBILITY = MessageVisibility(
    audience=NoRunAudience(reason=_STEP_ERRORED_REASON),
    wake=WakeNever(),
)

STEP_FAILED_VISIBILITY = MessageVisibility(
    audience=NoRunAudience(reason=_RECEIPT_IS_THE_REPORT),
    wake=WakeNever(),
)

STEP_CANCELLED_VISIBILITY = MessageVisibility(
    audience=NoRunAudience(reason=_STEP_CANCELLED_REASON),
    wake=WakeNever(),
)

RUN_COMPRESSION_REQUEST_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeNever(),
    lane=FixedLane(mode=StepMode.COMPRESSION),
)

RUN_MAINTENANCE_REQUEST_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeNever(),
    lane=FixedLane(mode=StepMode.MAINTENANCE),
)

STEP_WRITE_RECEIPT_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeNever(),
    # The receipt is minted by decide_record_step_exit in the very batch that
    # can also carry TASK_WAITING, so waking on it would let a Task that
    # writes a file and then parks be pulled back out of that suspension by
    # the runtime's own record of the write -- the same reason
    # task.handle_type_first_reachable beside it is not a wake. It still
    # reaches the Agent: it joins the mailbox of whichever Step the Task takes
    # next, whenever something real decides that Step happens
    # (a-written-effect-comes-back-as-a-receipt).
    #
    # The lane is the producing Step's, for the reason the step.report beside
    # it carries one: a compression or maintenance correction Step must see
    # its own writes and no others (LANE-INHERITANCE-001).
    lane=ProducingStepLane(step_field="step_id"),
)

STEP_CHECK_RECEIPT_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeNever(),
    # The same reason the write receipt beside it never wakes: both are minted
    # by decide_record_step_exit in the very batch that can also carry
    # TASK_WAITING, so waking on one would let a Task that checks its own
    # output and then parks be pulled back out of that suspension by the
    # runtime's own record of the check. A passing check never wakes a parked
    # Task, and the parked-waker rules are untouched: the
    # receipt joins the mailbox of whichever Step the Task takes next, whenever
    # something real decides that Step happens (CHKRCPT-005).
    #
    # The lane is the producing Step's, for the reason the step.report and the
    # write receipt beside it carry one: a compression or maintenance
    # correction Step sees its own checks and no others.
    lane=ProducingStepLane(step_field="step_id"),
)

__all__ = [
    "RUN_COMPRESSION_REQUEST_VISIBILITY",
    "RUN_FAILURE_VISIBILITY",
    "RUN_LIFECYCLE_VISIBILITY",
    "RUN_MAINTENANCE_REQUEST_VISIBILITY",
    "STEP_CANCELLED_VISIBILITY",
    "STEP_CHECK_RECEIPT_VISIBILITY",
    "STEP_COMPLETED_VISIBILITY",
    "STEP_ERRORED_VISIBILITY",
    "STEP_FAILED_VISIBILITY",
    "STEP_WRITE_RECEIPT_VISIBILITY",
]
