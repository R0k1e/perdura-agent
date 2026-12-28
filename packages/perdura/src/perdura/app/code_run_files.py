"""The recorded file requests of one CodeRun, placed under its folder roots."""

import posixpath
from dataclasses import dataclass

from perdura.abi.execution.syscall import OperationRecord
from perdura.app.file_diffs import captured_file_changes
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunFilesView,
    DashboardCodeRunId,
)
from perdura.contracts.dashboard.filesystem import (
    DashboardFileTouchDirection,
    DashboardRecordedFileLocation,
    DashboardRecordedFileTouch,
)
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.kernel.context.code_run_state import code_run_public_execution_id
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.rows import CODE_RUN_RECORD, OPERATION
from perdura.kernel.operation.file_paths import recorded_file_operations
from perdura.primitive.identities import ContextId, InferenceAddress, OperationId, RunId

_MAX_TOUCHED_FILES = 20

FileRootBoundaries = tuple[tuple[FilesystemRoot, str, ContextId], ...]


@dataclass(frozen=True, slots=True)
class CodeRunFileCalls:
    """The calls one CodeRun made, and whose folders and settings they used."""

    now: ContextNow
    code_run_id: DashboardCodeRunId
    inference_id: InferenceAddress | None
    operations: tuple[OperationRecord, ...]
    legacy_run_id: RunId | None = None


def code_run_file_calls(rows: ContextRows, *, code_run_id: str) -> CodeRunFileCalls:
    record = rows.get(CODE_RUN_RECORD, code_run_id)
    now = context_now(rows)
    if record is None:
        raise LookupError(
            f"CodeRun {code_run_id} is absent from Context {now.record.context_id}"
        )
    return CodeRunFileCalls(
        now=now,
        code_run_id=DashboardCodeRunId(str(record.code_run_id)),
        inference_id=code_run_public_execution_id(record),
        legacy_run_id=record.run_id,
        operations=()
        if record.claim_id is None
        else rows.where(OPERATION, "claim", str(record.claim_id)),
    )


def code_run_files_view(
    calls: CodeRunFileCalls,
    configuration: ResolvedContext,
    roots: ContextFilesystemProjection,
) -> DashboardCodeRunFilesView:
    operations = calls.operations
    owner = calls.now.record.context_id
    boundaries = (
        (FilesystemRoot.WORKSPACE, str(roots.workdir), owner),
        (FilesystemRoot.AGENT, str(roots.shared_root), owner),
        (
            FilesystemRoot.USER,
            str(roots.user_root),
            configuration.lineage[0].context_id,
        ),
    )
    grouped: dict[str, tuple[list[DashboardFileTouchDirection], list[OperationId]]] = {}
    for operation, recorded_path, direction in recorded_file_operations(operations):
        path = posixpath.normpath(recorded_path)
        directions, touched = grouped.setdefault(path, ([], []))
        if direction is not None:
            projected = DashboardFileTouchDirection(direction.value)
            if projected not in directions:
                directions.append(projected)
        touched.append(operation.operation_id)
    rows = tuple(
        DashboardRecordedFileTouch(
            path=path,
            directions=tuple(directions),
            touch_count=len(touched),
            operation_ids=tuple(touched),
            location=recorded_file_location(path, boundaries),
        )
        for path, (directions, touched) in tuple(grouped.items())[:_MAX_TOUCHED_FILES]
    )
    return DashboardCodeRunFilesView(
        context_id=owner,
        code_run_id=calls.code_run_id,
        touched_files=rows,
        touched_file_count=len(grouped),
        touched_files_truncated=len(grouped) > len(rows),
        changes=captured_file_changes(operations),
    )


def recorded_file_location(
    path: str, boundaries: FileRootBoundaries
) -> DashboardRecordedFileLocation | None:
    matched = tuple(
        (root, posixpath.normpath(base), owner)
        for root, base, owner in boundaries
        if path == posixpath.normpath(base)
        or path.startswith(f"{posixpath.normpath(base).rstrip('/')}/")
    )
    if not matched:
        return None
    root, base, owner = max(matched, key=lambda item: len(item[1]))
    return DashboardRecordedFileLocation(
        root=root,
        relative_path=posixpath.relpath(path, base),
        source_context_id=owner,
    )
