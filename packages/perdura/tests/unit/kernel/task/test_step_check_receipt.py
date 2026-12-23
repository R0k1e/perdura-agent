"""A Step exit records no check receipt, and a passing check's bound holds.

No Host runs Steps any more; the one Step exit still decided is recovery's,
which knows nothing of what the lost code checked. The label bound of a
passing check is declared beside the receipt shape in the ABI.
"""

from __future__ import annotations

from helpers.compound_context_facts import observations
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    RUN_ID,
    execution_record,
    exit_command,
    project_context_batch,
    recorded_step_batch,
    state_with_active_step,
    tool_call,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.execution.verification import (
    CHECK_LABEL_CHARACTERS,
    VerifyPassReceipt,
)
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.commands import RunWait
from perdura.kernel.run.idle import run_idle_view
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.kernel.run.messages import STEP_EXIT_RECORDED
from perdura.primitive.text import CELL_MARK


def _pass_row(key: str, *, label: str) -> ToolCallRecord:
    receipt = VerifyPassReceipt(label=label)
    return tool_call(
        key,
        "verify",
        None,
        result=receipt.model_dump(mode="json"),
    )


def test_the_sandbox_receipt_carries_the_label_bound() -> None:
    """CHKRCPT-004: the label bound is declared once, beside the receipt shape."""

    receipt = VerifyPassReceipt(label="x" * (CHECK_LABEL_CHARACTERS * 2))

    assert len(receipt.label) == CHECK_LABEL_CHARACTERS
    assert receipt.label.endswith(CELL_MARK)


def test_a_step_that_only_checked_and_parked_still_settles_idle() -> None:
    """A Step whose only output is passing checks parks and wakes nothing.

    It commits the WAITING Run and `run.idle`, no `step.report` because the
    Step carried nothing else, and no check receipt. `run.idle` is the
    observable proof that nothing in this batch wakes the Run.
    """

    state = state_with_active_step()
    command = exit_command(
        transition=RunWait(
            message_ids=(),
            reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED),
        ),
        execution=execution_record(tool_calls=(_pass_row("call-1", label="rows"),)),
    )

    batch = recorded_step_batch(command, state)
    names = tuple(message.meta.name for message in observations(batch))

    assert STEP_CHECK_RECEIPT not in names
    settled = project_context_batch(state, batch)
    assert run_by_id(settled, RUN_ID).phase is RunPhase.WAITING
    assert (
        next_step_wake_message_ids(
            settled,
            run_by_id(settled, RUN_ID),
            pending_lane_from(context_message_registry()),
            context_message_registry(),
        )
        == ()
    )
    assert STEP_EXIT_RECORDED in names
    assert any(run_idle_view(message) is not None for message in observations(batch))
    reports = tuple(
        message for message in observations(batch) if message.meta.name == STEP_REPORT
    )
    assert reports == ()
