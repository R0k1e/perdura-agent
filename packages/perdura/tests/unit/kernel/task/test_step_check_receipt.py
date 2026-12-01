"""What one Step's passing checks come back as, and what bounds that receipt.

CHKRCPT-001, CHKRCPT-002, CHKRCPT-004 and CHKRCPT-006 at the minting boundary:
the receipt is derived from `RecordStepExit.execution.tool_calls` and from
nothing else, one line per passing call, each line and the line count bounded,
and a Step whose recorded Run transition ends its Run mints none.
"""

from __future__ import annotations

from helpers.compound_context_facts import observations
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    cancelling,
    continue_exit,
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
from perdura.abi.notice.message import require_closed_frozen_model_instance
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.execution.agent_prompt_mailbox_fold import mailbox_gist_characters
from perdura.kernel.execution.step_check_receipt import (
    CHECK_RECEIPT_LINE_CHARACTERS,
    MAX_CHECK_RECEIPT_LINES,
    STEP_CHECK_RECEIPT,
    StepCheckReceipt,
)
from perdura.kernel.execution.step_check_receipt_assembly import (
    step_check_receipt_messages,
)
from perdura.kernel.execution.step_check_receipt_transform import (
    agent_visible_check_receipt,
)
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunWait,
)
from perdura.kernel.run.idle import run_idle_view
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.kernel.run.messages import STEP_EXIT_RECORDED
from perdura.primitive.text import CELL_MARK, MAILBOX_ITEM_TEXT_CHAR_LIMIT


def _pass_row(key: str, *, label: str) -> ToolCallRecord:
    receipt = VerifyPassReceipt(label=label)
    return tool_call(
        key,
        "verify",
        None,
        result=receipt.model_dump(mode="json"),
    )


def _receipt(command: RecordStepExit) -> StepCheckReceipt:
    messages = step_check_receipt_messages(command)
    assert len(messages) == 1
    (minted,) = messages
    assert minted.meta.name == STEP_CHECK_RECEIPT
    payload = require_closed_frozen_model_instance(
        minted.data,
        model_type=StepCheckReceipt,
        location="test.step_check_receipt",
    )
    assert (payload.context_id, payload.run_id) == (CONTEXT_ID, RUN_ID)
    assert payload.step_id == STEP_ID
    return payload


def test_each_passing_call_becomes_one_line() -> None:
    """CHKRCPT-001 and CHKRCPT-004: one line per passing call."""

    command = continue_exit(
        execution=execution_record(
            tool_calls=(
                _pass_row("call-1", label="extracted rows"),
                _pass_row("call-2", label="total"),
            )
        )
    )

    receipt = _receipt(command)

    assert receipt.lines == (
        "verify ok 'extracted rows'",
        "verify ok 'total'",
    )
    assert receipt.checks_not_listed == 0


def test_a_step_with_no_passing_check_mints_nothing() -> None:
    """CHKRCPT-002: the receipt's only input is the Step's own audit trail."""

    command = continue_exit(
        execution=execution_record(tool_calls=(tool_call("call-1", "shell.get", None),))
    )

    assert step_check_receipt_messages(command) == ()


def test_a_failed_call_carries_no_line_while_the_passes_survive() -> None:
    """CHKRCPT-006: a raised check records an error row and no pass receipt."""

    command = continue_exit(
        failed=True,
        execution=execution_record(
            tool_calls=(
                _pass_row("call-1", label="rows"),
                tool_call("call-2", "verify", None, error="CheckFailed"),
            )
        ),
    )

    receipt = _receipt(command)

    assert receipt.lines == ("verify ok 'rows'",)


def test_a_step_that_ends_its_task_mints_no_receipt() -> None:
    """CHKRCPT-001: no later Step of that Run would read one."""

    command = continue_exit(
        execution=execution_record(tool_calls=(_pass_row("call-1", label="rows"),))
    )

    state = cancelling(state_with_active_step())
    batch = recorded_step_batch(command, state)
    minted = tuple(
        message for message in batch if message.meta.name == STEP_CHECK_RECEIPT
    )

    assert minted == ()
    assert state.run(RUN_ID).phase is RunPhase.CANCELLING
    assert project_context_batch(state, batch).run(RUN_ID).phase is RunPhase.CANCELLED


def test_more_passing_calls_than_fit_state_how_many_were_left_out() -> None:
    """CHKRCPT-004: a truncated receipt says so rather than reading as a short one."""

    left_out = 3
    command = continue_exit(
        execution=execution_record(
            tool_calls=tuple(
                _pass_row(f"call-{index}", label=f"batch {index}")
                for index in range(MAX_CHECK_RECEIPT_LINES + left_out)
            )
        )
    )

    receipt = _receipt(command)

    assert len(receipt.lines) == MAX_CHECK_RECEIPT_LINES
    assert receipt.checks_not_listed == left_out
    assert receipt.lines[0] == "verify ok 'batch 0'"


def test_a_long_label_is_cut_where_the_bound_says() -> None:
    """CHKRCPT-004: the label bound is visible, and the line stays inside its ceiling."""

    command = continue_exit(
        execution=execution_record(tool_calls=(_pass_row("call-1", label="l" * 90),))
    )

    receipt = _receipt(command)

    (line,) = receipt.lines
    clipped = f"{'l' * (CHECK_LABEL_CHARACTERS - len(CELL_MARK))}{CELL_MARK}"
    assert line == f"verify ok '{clipped}'"
    assert len(line) <= CHECK_RECEIPT_LINE_CHARACTERS
    assert not line.endswith(CELL_MARK)


def test_the_sandbox_receipt_carries_the_label_bound() -> None:
    """CHKRCPT-004: the label bound is declared once, beside the receipt shape."""

    receipt = VerifyPassReceipt(label="x" * (CHECK_LABEL_CHARACTERS * 2))

    assert len(receipt.label) == CHECK_LABEL_CHARACTERS
    assert receipt.label.endswith(CELL_MARK)


def test_a_step_that_only_checked_and_parked_still_settles_idle() -> None:
    """CHKRCPT-005: the receipt rides the parking batch and wakes nothing.

    A Step whose only output is passing checks followed by `suspend()` commits
    exactly what it commits without the receipt -- the WAITING Run and
    `run.idle`, and no `step.report`, because the Step carried nothing else --
    plus the receipt itself. `run.idle` is the observable proof that nothing
    in this batch wakes the Run, so no further Step is admitted for it.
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

    assert STEP_CHECK_RECEIPT in names
    settled = project_context_batch(state, batch)
    assert settled.run(RUN_ID).phase is RunPhase.WAITING
    assert (
        next_step_wake_message_ids(
            settled,
            settled.run(RUN_ID),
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


def test_a_maximal_check_receipt_fits_one_mailbox_item() -> None:
    """AUTHORED-003: the line and count bounds keep the receipt inside the item's.

    Every line is at its ceiling and made of the printable character the
    rendering doubles, with the largest count it could state beside them.
    """

    receipt = StepCheckReceipt(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        step_id=STEP_ID,
        lines=tuple(
            "\\" * CHECK_RECEIPT_LINE_CHARACTERS for _ in range(MAX_CHECK_RECEIPT_LINES)
        ),
        checks_not_listed=10**9,
    )

    assert (
        mailbox_gist_characters(agent_visible_check_receipt(receipt))
        <= MAILBOX_ITEM_TEXT_CHAR_LIMIT
    )
