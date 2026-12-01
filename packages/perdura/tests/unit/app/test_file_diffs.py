"""A captured-write Diff projection uses WholeFileDiff names, not ACP types.

Behavior tests for `perdura.app.file_diffs.step_file_changes`: the
read-only projection from a Step's recorded file-write Operations into
whole-file Diff-shaped change facts. Every test builds `JobActorState`
directly (the same pattern `test_task_history_queries.py` uses for
`step_recorded_file_operations`) so the assertions exercise the real join,
not a mock of it.
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass

import perdura.abi.execution.file_write_capture as file_write_capture
import perdura.app.file_diffs as file_diffs
import pytest
from perdura.abi.execution.file_write_capture import (
    CapturedFileChange,
    WholeFileDiff,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.app.file_diffs import CapturedFileChangeKind, step_file_changes
from perdura.kernel.execution.step_write_receipt import (
    WriteReceiptContent,
    WriteReceiptCounts,
    WriteReceiptKindCounts,
    WriteReceiptProjection,
)
from perdura.kernel.execution.step_write_receipt_transform import agent_visible_receipt
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_STEP_ID = StepId("step-1")


@dataclass(frozen=True)
class RecordedOperations:
    operations: OperationState


def _state(*, operations: tuple[OperationRecord, ...] = ()) -> RecordedOperations:
    return RecordedOperations(OperationState(operations=operations))


def _write_operation(
    operation_id: str,
    *,
    name: str,
    arguments: dict[str, object],
) -> OperationRecord:
    return OperationRecord(
        operation_id=OperationId(operation_id),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        origin=StepOperationOrigin(step_id=_STEP_ID),
        request=SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments=arguments,
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=OccurredAt(30.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"{operation_id}:succeeded"),
        terminal_at=OccurredAt(2.0),
        result=SyscallResult(value={}),
    )


def test_captured_write_projects_a_diff_with_whole_file_content() -> None:
    operation = _write_operation(
        "write-1",
        name="file.write",
        arguments={
            "path": "/task/task-1/report.txt",
            "before_status": "captured",
            "before_text": "old contents",
            "after_status": "captured",
            "after_text": "new contents",
        },
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    assert len(projection.changes) == 1
    change = projection.changes[0]
    assert isinstance(change, CapturedFileChange)
    assert change.kind is CapturedFileChangeKind.DIFF
    assert change.kind.value == "diff"
    assert change.path == "/task/task-1/report.txt"
    assert change.operation_ids == (OperationId("write-1"),)
    assert change.diff is not None
    assert isinstance(change.diff, WholeFileDiff)
    assert change.diff.model_dump() == {
        "path": "/task/task-1/report.txt",
        "new_text": "new contents",
        "old_text": "old contents",
    }
    assert change.no_diff_reason is None


def test_genuinely_new_file_maps_absent_before_to_old_text_none() -> None:
    """A real `ABSENT` before-state is a `Diff` with `old_text: None` -- not
    "no diff" -- distinct from every other reason before-content is missing.
    """
    operation = _write_operation(
        "write-1",
        name="file.write",
        arguments={
            "path": "/task/task-1/brand-new.txt",
            "before_status": "absent",
            "before_text": None,
            "after_status": "captured",
            "after_text": "hello",
        },
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    change = projection.changes[0]
    assert change.kind is CapturedFileChangeKind.DIFF
    assert change.diff is not None
    assert change.diff.old_text is None
    assert change.diff.new_text == "hello"
    assert change.no_diff_reason is None


@pytest.mark.parametrize(
    "before_status",
    ["over_threshold", "not_utf8", "not_a_regular_file"],
)
def test_uncapturable_before_content_never_fabricates_old_text_none(
    before_status: str,
) -> None:
    """`over_threshold`/`not_utf8`/`not_a_regular_file` before-content is
    "unknown," never represented as a `Diff` with `old_text: None` -- that
    spelling is reserved for a genuine `ABSENT`. `no_diff_reason` states
    exactly which of those the before-side status was.
    """
    operation = _write_operation(
        "write-1",
        name="file.write",
        arguments={
            "path": "/task/task-1/huge.bin",
            "before_status": before_status,
            "before_text": None,
            "after_status": "captured",
            "after_text": "small now",
        },
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    change = projection.changes[0]
    assert change.kind is CapturedFileChangeKind.CHANGE_NO_DIFF
    assert change.diff is None
    assert change.no_diff_reason is WriteContentCaptureStatus(before_status)


@pytest.mark.parametrize(
    "after_status",
    ["over_threshold", "not_utf8", "not_a_regular_file"],
)
def test_uncapturable_after_content_projects_change_no_diff(
    after_status: str,
) -> None:
    """`no_diff_reason` states the after-side status responsible when the
    after side is not `CAPTURED`, per Decision point 2.
    """
    operation = _write_operation(
        "write-1",
        name="file.write",
        arguments={
            "path": "/task/task-1/huge.bin",
            "before_status": "absent",
            "before_text": None,
            "after_status": after_status,
            "after_text": None,
        },
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    change = projection.changes[0]
    assert change.kind is CapturedFileChangeKind.CHANGE_NO_DIFF
    assert change.diff is None
    assert change.no_diff_reason is WriteContentCaptureStatus(after_status)


def test_deletion_projects_change_no_diff_never_a_diff_with_empty_new_text() -> None:
    """A whole-file Diff requires after-content; a deletion has none, so it
    can never be a Diff -- it is a known write with no representable
    after-content, the same class as an uncapturable write.
    """
    operation = _write_operation(
        "unlink-1",
        name="file.unlink",
        arguments={
            "path": "/task/task-1/scratch.txt",
            "before_status": "captured",
            "before_text": "temporary content",
            "after_status": "absent",
            "after_text": None,
        },
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    change = projection.changes[0]
    assert change.kind is CapturedFileChangeKind.CHANGE_NO_DIFF
    assert change.diff is None
    assert change.no_diff_reason is WriteContentCaptureStatus.ABSENT


def test_write_operation_missing_capture_shape_never_becomes_a_diff() -> None:
    """A WRITE-direction record with no `before_status`/`after_status` keys
    at all -- no whole-file capture shape -- is WRITE-direction (eligible per
    the join) but must never be packaged into a `Diff` from whatever
    arguments it does carry.
    """
    operation = _write_operation(
        "write-1",
        name="file.write",
        arguments={
            "path": "/task/task-1/config.py",
            "old_string": "DEBUG = False",
            "new_string": "DEBUG = True",
        },
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    change = projection.changes[0]
    assert change.kind is CapturedFileChangeKind.CHANGE_NO_DIFF
    assert change.diff is None
    assert change.operation_ids == (OperationId("write-1"),)
    assert change.no_diff_reason is None


def test_captured_claim_with_missing_text_leaves_no_diff_reason_unrecognized() -> None:
    """`after_status: "captured"` with no `after_text` string is a malformed
    record, not a stated reason -- `no_diff_reason` stays `None` rather than
    reporting `CAPTURED` as the reason no `Diff` exists, which would be a
    contradiction (Decision point 2's "a record `_whole_file_text` does not
    recognize... leaves `no_diff_reason` `None`").
    """
    operation = _write_operation(
        "write-1",
        name="file.write",
        arguments={
            "path": "/task/task-1/report.txt",
            "before_status": "absent",
            "before_text": None,
            "after_status": "captured",
            "after_text": None,
        },
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    change = projection.changes[0]
    assert change.kind is CapturedFileChangeKind.CHANGE_NO_DIFF
    assert change.diff is None
    assert change.no_diff_reason is None


def test_read_direction_operations_are_never_projected() -> None:
    operation = _write_operation(
        "read-1",
        name="file.show",
        arguments={"path": "/task/task-1/config.py"},
    )
    state = _state(operations=(operation,))

    projection = step_file_changes(state, _STEP_ID)

    assert projection.changes == ()


def test_no_recorded_operations_yields_no_changes() -> None:
    state = _state()

    projection = step_file_changes(state, _STEP_ID)

    assert projection.changes == ()


def test_query_performs_no_filesystem_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Required enforcement: no stat, directory walk, content read, or
    existence inference at query time. Every filesystem primitive the
    capture layer could reach is patched to explode; the projection must
    never call any of them -- there is no scan of any kind here, only a
    join over already-committed Operation records.
    """

    def _forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("step_file_changes must perform no filesystem I/O")

    operation = _write_operation(
        "write-1",
        name="file.write",
        arguments={
            "path": "/task/task-1/report.txt",
            "before_status": "captured",
            "before_text": "old",
            "after_status": "captured",
            "after_text": "new",
        },
    )
    state = _state(operations=(operation,))

    # Scoped tightly around the call under test and undone immediately
    # after: patching `os.stat`/`os.walk`/`open` process-wide would also trip
    # up pytest's own tmp-directory bookkeeping in a later, unrelated
    # fixture teardown if left installed past this point.
    monkeypatch.setattr(os, "stat", _forbidden)
    monkeypatch.setattr(os, "lstat", _forbidden)
    monkeypatch.setattr(os, "walk", _forbidden)
    monkeypatch.setattr("builtins.open", _forbidden)
    try:
        projection = step_file_changes(state, _STEP_ID)
    finally:
        monkeypatch.undo()

    assert len(projection.changes) == 1


def test_agent_visible_receipt_keeps_path_kind_diff_old_text_new_text() -> None:
    """Mailbox JSON for a captured write stays path/kind/diff/old_text/new_text."""

    visible = agent_visible_receipt(
        WriteReceiptProjection(
            counts=WriteReceiptCounts(
                changed_total=1, by_kind=WriteReceiptKindCounts(text=1)
            ),
            content=(
                WriteReceiptContent(
                    path="report.txt",
                    change=CapturedFileChange(
                        path="report.txt",
                        kind=CapturedFileChangeKind.DIFF,
                        diff=WholeFileDiff(
                            path="report.txt",
                            new_text="new contents",
                            old_text="old contents",
                        ),
                    ),
                ),
            ),
        )
    )

    assert visible["content"] == [
        {
            "path": "report.txt",
            "change": {
                "path": "report.txt",
                "kind": "diff",
                "diff": {
                    "path": "report.txt",
                    "new_text": "new contents",
                    "old_text": "old contents",
                },
            },
        }
    ]


def test_retired_acp_type_names_are_not_on_the_public_surface() -> None:
    """The captured-write projection has one name; the ACP prefix is gone."""

    retired_names = frozenset(
        {
            "AcpDiff",
            "AcpFileChange",
            "AcpFileChangeKind",
            "StepAcpFileChanges",
            "step_acp_file_changes",
        }
    )
    public_names = frozenset(file_write_capture.__all__) | frozenset(file_diffs.__all__)
    assert public_names.isdisjoint(retired_names)
    for name in retired_names:
        assert not hasattr(file_write_capture, name)
        assert not hasattr(file_diffs, name)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("perdura.app.acp_file_diffs")
