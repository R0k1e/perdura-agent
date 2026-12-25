"""Workspace evidence joins exact native ownership and recorded captures."""

from dataclasses import replace
from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.execution.file_write_capture import CAPTURED_FILE_WRITE_OPS
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_files import (
    CodeRunFileCalls,
    code_run_file_calls,
    code_run_files_view,
)
from perdura.contracts.dashboard.code_runs import DashboardCodeRunId
from perdura.contracts.dashboard.filesystem import DashboardFileTouchDirection
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)


def _recorded_workspace(
    tmp_path: Path,
) -> tuple[CodeRunFileCalls, ContextFilesystemProjection]:
    owner = ContextId("owner")
    record = ContextRecord(
        context_id=owner,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Work",
        instructions="",
        opened_message_id=MessageId("opened"),
    )
    roots = ContextFilesystemProjection(
        workspace_namespace=FilesystemNamespace.TASK,
        user_namespace=FilesystemNamespace.HOST,
        workspace_owner_context_id=owner,
        context_id=owner,
        run_id=None,
        user_root=tmp_path / "personal",
        workdir=tmp_path / "work",
        shared_root=tmp_path / "shared",
    )
    operation = OperationRecord(
        context_id=owner,
        run_id=None,
        operation_id=OperationId("write"),
        origin=CodeRunOperationOrigin(claim_message_id=MessageId("claim")),
        request=SyscallRequest(
            name=SyscallName("file.write"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "path": str(roots.workdir / "report.txt"),
                "before_status": "captured",
                "before_text": "old",
                "after_status": "captured",
                "after_text": "new",
            },
        ),
        request_message_id=MessageId("requested"),
        requested_at=OccurredAt(1),
        deadline_at=OccurredAt(10),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("written"),
        terminal_at=OccurredAt(2),
        result=SyscallResult(value={}),
    )
    calls = CodeRunFileCalls(
        now=ContextNow(position=LogPosition(1), record=record),
        code_run_id=DashboardCodeRunId("code"),
        inference_id=None,
        operations=(operation,),
    )
    return calls, roots


def test_workspace_evidence_uses_frozen_roots_and_capture_without_reading_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls, roots = _recorded_workspace(tmp_path)
    operation = calls.operations[0]

    def refuse_io(*args: object, **kwargs: object) -> None:
        raise AssertionError("Evidence must not read the current filesystem")

    monkeypatch.setattr(Path, "read_bytes", refuse_io)
    monkeypatch.setattr(Path, "stat", refuse_io)
    configuration = resolve_context(ContextLineage(nodes=(calls.now.record,)))
    evidence = code_run_files_view(calls, configuration, roots)
    assert (evidence.context_id, evidence.code_run_id) == (
        calls.now.record.context_id,
        "code",
    )
    assert evidence.touched_files[0].operation_ids == (operation.operation_id,)
    assert evidence.touched_files[0].location is not None
    assert evidence.touched_files[0].location.relative_path == "report.txt"
    assert evidence.changes[0].diff is not None
    assert evidence.changes[0].diff.old_text == "old"
    assert evidence.changes[0].diff.new_text == "new"


def test_workspace_evidence_bounds_rows_without_shortening_recorded_paths(
    tmp_path: Path,
) -> None:
    calls, roots = _recorded_workspace(tmp_path)
    original = calls.operations[0]
    long_name = "segment" * 70 + ".txt"
    names = (long_name, *(f"report-{index}.txt" for index in range(20)))
    operations = tuple(
        original.model_copy(
            update={
                "operation_id": OperationId(f"write-{index}"),
                "request": SyscallRequest(
                    name=SyscallName("file.write"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={"path": str(roots.workdir / name)},
                ),
            }
        )
        for index, name in enumerate(names)
    )
    calls = replace(calls, operations=operations)
    configuration = resolve_context(ContextLineage(nodes=(calls.now.record,)))
    evidence = code_run_files_view(calls, configuration, roots)
    assert evidence.touched_file_count == 21
    assert len(evidence.touched_files) == 20
    assert evidence.touched_files_truncated
    assert evidence.touched_files[0].path == str(roots.workdir / long_name)


def test_workspace_evidence_classifies_every_captured_write_without_filesystem_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls, roots = _recorded_workspace(tmp_path)
    original = calls.operations[0]
    names = sorted(CAPTURED_FILE_WRITE_OPS)
    operations = tuple(
        original.model_copy(
            update={
                "operation_id": OperationId(f"write-{index}"),
                "request": SyscallRequest(
                    name=SyscallName(name),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={"path": str(roots.workdir / f"absent-{index}")},
                ),
            }
        )
        for index, name in enumerate(names)
    )
    calls = replace(calls, operations=operations)

    def refuse_io(*args: object, **kwargs: object) -> None:
        raise AssertionError("Recorded classification must not inspect current files")

    monkeypatch.setattr(Path, "stat", refuse_io)
    monkeypatch.setattr(Path, "read_bytes", refuse_io)
    configuration = resolve_context(ContextLineage(nodes=(calls.now.record,)))
    view = code_run_files_view(calls, configuration, roots)
    assert len(view.touched_files) == len(names)
    for index, row in enumerate(view.touched_files):
        assert row.path == str(roots.workdir / f"absent-{index}")
        assert row.directions == (DashboardFileTouchDirection.WRITE,)
        assert row.operation_ids == (operations[index].operation_id,)


@pytest.mark.anyio
async def test_a_code_run_names_only_its_own_calls_in_their_order(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        inference = await context.answers(await context.hears("Write both files"))
        first = await context.runs("first", inference)
        wrote = await context.calls(first, "file.write", {"path": "a.txt"})
        await context.returns(wrote)
        read = await context.calls(first, "file.read", {"path": "a.txt"})
        await context.returns(read)
        await context.ends(first)
        second = await context.runs("second", inference, turn=1)
        other = await context.calls(second, "file.write", {"path": "b.txt"})

        asked = await context.store.read(
            lambda rows: code_run_file_calls(rows, code_run_id="first")
        )
        assert [item.operation_id for item in asked.operations] == [
            wrote.operation_id,
            read.operation_id,
        ]
        assert asked.inference_id == inference.origin.operation_id
        assert asked.now.record.context_id == context.store.context_id
        running = await context.store.read(
            lambda rows: code_run_file_calls(rows, code_run_id="second")
        )
        assert [item.operation_id for item in running.operations] == [
            other.operation_id
        ]
        with pytest.raises(LookupError, match="absent"):
            await context.store.read(
                lambda rows: code_run_file_calls(rows, code_run_id="none")
            )
    finally:
        await context.close()
