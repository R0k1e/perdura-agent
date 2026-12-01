"""One captured write costs the same however many writes the Step already made.

The write-capture ledger holds every write of the current Step. Settling the
pending entry of the path a new write opens, and offering resolved entries for
early carry on each outgoing syscall, used to walk the whole ledger, so a Step
that wrote N files did N-squared work. This counts the work a Step's
writes do at two sizes: four times the writes may cost at most about four times the
work. The resolved ledger itself is checked beside it, so the counting cannot
pass by dropping or reordering an entry.
"""

from __future__ import annotations

from helpers.work_counters import counting_executed_lines
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    FILE_WRITE_OP_UNLINK,
    WriteContentCaptureStatus,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq

_ABSENT = WriteContentCaptureStatus.ABSENT
_CAPTURED = WriteContentCaptureStatus.CAPTURED


def _context() -> SandboxProcessContext:
    ctx = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        patch={},
        workdir="/workdir",
        runtime_identity="ledger",
    )
    ctx.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        first_operation_ordinal=2,
    )
    return ctx


def _step_of_writes(
    ctx: SandboxProcessContext, write_count: int
) -> list[dict[str, object]]:
    """Open each path twice and unlink every tenth, carrying as syscalls would."""

    carried: list[dict[str, object]] = []
    for index in range(write_count):
        path = f"/workdir/file-{index}.txt"
        ctx.record_pending_write(
            op_name=FILE_WRITE_OP_OPEN_WRITE,
            path=path,
            before_status=_ABSENT,
            before_text=None,
        )
        ctx.record_pending_write(
            op_name=FILE_WRITE_OP_OPEN_WRITE,
            path=path,
            before_status=_CAPTURED,
            before_text=f"first {index}",
        )
        if index % 10 == 0:
            ctx.record_completed_write(
                op_name=FILE_WRITE_OP_UNLINK,
                path=path,
                before_status=_CAPTURED,
                before_text=f"second {index}",
                after_status=_ABSENT,
                after_text=None,
            )
        carried.extend(ctx.take_resolved_writes_for_early_carry())
    return carried


def _work(write_count: int) -> int:
    ctx = _context()
    with counting_executed_lines() as count:
        _step_of_writes(ctx, write_count)
    return count.lines


def test_four_times_the_writes_cost_at_most_about_four_times_the_work() -> None:
    small = _work(400)
    large = _work(1600)

    assert large <= 4.5 * small, (
        f"ledger work grew faster than the writes; small={small} large={large}"
    )


def _shape(entries: list[dict[str, object]]) -> list[tuple[object, ...]]:
    return [
        (
            entry["op_name"],
            entry["path"],
            entry["before_text"],
            entry["after_status"],
            entry["after_text"],
        )
        for entry in entries
    ]


def test_each_write_crosses_once_settled_by_the_next_write_to_its_path() -> None:
    ctx = _context()
    carried = _step_of_writes(ctx, 3)
    flushed = ctx.resolved_step_file_writes()

    open_write, unlink = FILE_WRITE_OP_OPEN_WRITE, FILE_WRITE_OP_UNLINK
    captured, absent = _CAPTURED.value, _ABSENT.value
    assert _shape(carried) == [
        (open_write, "/workdir/file-0.txt", None, captured, "first 0"),
        (open_write, "/workdir/file-0.txt", "first 0", captured, "second 0"),
        (unlink, "/workdir/file-0.txt", "second 0", absent, None),
        (open_write, "/workdir/file-1.txt", None, captured, "first 1"),
        (open_write, "/workdir/file-2.txt", None, captured, "first 2"),
    ]
    # The last open of a path nothing reopened is settled once, at Step end,
    # and only there.
    assert _shape(flushed) == [
        (open_write, "/workdir/file-1.txt", "first 1", absent, None),
        (open_write, "/workdir/file-2.txt", "first 2", absent, None),
    ]
    assert ctx.resolved_step_file_writes() == flushed
