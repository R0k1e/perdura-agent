"""Workspace evidence joins exact native ownership and recorded captures."""

from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.execution.file_write_capture import CAPTURED_FILE_WRITE_OPS
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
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
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_file_evidence import project_workspace_evidence
from perdura.contracts.dashboard.filesystem import DashboardFileTouchDirection
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)


def _recorded_workspace(
    tmp_path: Path,
) -> tuple[ContextState, ContextFilesystemProjection]:
    owner, run_id, step_id = ContextId("owner"), RunId("run"), StepId("step")
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=owner,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Work",
                instructions="",
                opened_message_id=MessageId("opened"),
            ),
        )
    )
    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=owner,
            run_id=run_id,
            operation_id=OperationId("invoke"),
        ),
        ContextLineage(nodes=(initial.record,)),
        configuration=resolve_context(ContextLineage(nodes=(initial.record,))),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    run = admitted.runs[0].model_copy(update={"step_ids": (step_id,)})
    step = StepProjection(
        context_id=owner,
        run_id=run_id,
        step_id=step_id,
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("started"),
        started_at=OccurredAt(1),
        inbox_message_ids=(),
    )
    roots = ContextFilesystemProjection(
        workspace_namespace=FilesystemNamespace.TASK,
        user_namespace=FilesystemNamespace.HOST,
        workspace_owner_context_id=owner,
        context_id=owner,
        run_id=run_id,
        user_root=tmp_path / "personal",
        workdir=tmp_path / "work",
        shared_root=tmp_path / "shared",
    )
    operation = OperationRecord(
        context_id=owner,
        run_id=run_id,
        operation_id=OperationId("write"),
        origin=StepOperationOrigin(step_id=step_id),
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
    state = admitted.model_copy(
        update={
            "runs": (run,),
            "steps": (step,),
            "operations": OperationState(operations=(operation,)),
        }
    )

    return state, roots


def test_workspace_evidence_uses_frozen_roots_and_capture_without_reading_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, roots = _recorded_workspace(tmp_path)
    run = state.runs[0]
    owner = state.record.context_id
    run_id, step_id = run.invocation.run_id, state.steps[0].step_id
    operation = state.operations.operations[0]

    def refuse_io(*args: object, **kwargs: object) -> None:
        raise AssertionError("Evidence must not read the current filesystem")

    monkeypatch.setattr(Path, "read_bytes", refuse_io)
    monkeypatch.setattr(Path, "stat", refuse_io)
    evidence = project_workspace_evidence(
        state, run_id, step_id, run.configuration, roots, observed_at=OccurredAt(3)
    )
    assert (evidence.context_id, evidence.run_id, evidence.step_id) == (
        owner,
        run_id,
        step_id,
    )
    assert evidence.touched_files[0].operation_ids == (operation.operation_id,)
    assert evidence.touched_files[0].location is not None
    assert evidence.touched_files[0].location.relative_path == "report.txt"
    assert evidence.captured_changes[0].diff is not None
    assert evidence.captured_changes[0].diff.old_text == "old"
    assert evidence.captured_changes[0].diff.new_text == "new"
    with pytest.raises(LookupError):
        project_workspace_evidence(
            state,
            run_id,
            StepId("another"),
            run.configuration,
            roots,
            observed_at=OccurredAt(3),
        )


def test_workspace_evidence_bounds_rows_without_shortening_recorded_paths(
    tmp_path: Path,
) -> None:
    state, roots = _recorded_workspace(tmp_path)
    original = state.operations.operations[0]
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
    state = state.model_copy(
        update={"operations": OperationState(operations=operations)}
    )
    run = state.runs[0]
    evidence = project_workspace_evidence(
        state,
        run.invocation.run_id,
        state.steps[0].step_id,
        run.configuration,
        roots,
        observed_at=OccurredAt(3),
    )
    assert evidence.touched_file_count == 21
    assert len(evidence.touched_files) == 20
    assert evidence.touched_files_truncated
    assert evidence.touched_files[0].path == str(roots.workdir / long_name)


def test_workspace_evidence_classifies_every_captured_write_without_filesystem_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, roots = _recorded_workspace(tmp_path)
    original = state.operations.operations[0]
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
    state = state.model_copy(
        update={"operations": OperationState(operations=operations)}
    )

    def refuse_io(*args: object, **kwargs: object) -> None:
        raise AssertionError("Recorded classification must not inspect current files")

    monkeypatch.setattr(Path, "stat", refuse_io)
    monkeypatch.setattr(Path, "read_bytes", refuse_io)
    run = state.runs[0]
    view = project_workspace_evidence(
        state,
        run.invocation.run_id,
        state.steps[0].step_id,
        run.configuration,
        roots,
        observed_at=OccurredAt(3),
    )
    assert len(view.touched_files) == len(names)
    for index, row in enumerate(view.touched_files):
        assert row.path == str(roots.workdir / f"absent-{index}")
        assert row.directions == (DashboardFileTouchDirection.WRITE,)
        assert row.operation_ids == (operations[index].operation_id,)
