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
    OwnRunAudience,
    ProducingStepLane,
    WakeNever,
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
    "RUN_MAINTENANCE_REQUEST_VISIBILITY",
    "STEP_CHECK_RECEIPT_VISIBILITY",
    "STEP_WRITE_RECEIPT_VISIBILITY",
]
