"""Recorded file evidence uses frozen roots and committed Operation captures."""

import posixpath

from perdura.app.file_diffs import step_file_changes
from perdura.contracts.dashboard.filesystem import (
    DashboardFileTouchDirection,
    DashboardRecordedFileLocation,
    DashboardRecordedFileTouch,
    DashboardWorkspaceEvidenceView,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.file_paths import step_recorded_file_operations
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_MAX_TOUCHED_FILES = 20

FileRootBoundaries = tuple[tuple[FilesystemRoot, str, ContextId], ...]


def project_workspace_evidence(
    state: ContextState,
    run_id: RunId,
    step_id: StepId,
    configuration: ResolvedContext,
    roots: ContextFilesystemProjection,
    *,
    observed_at: OccurredAt,
) -> DashboardWorkspaceEvidenceView:
    run = state.run(run_id)
    step = state.find_step(step_id)
    if step is None or step.run_id != run_id or step_id not in run.step_ids:
        raise LookupError("Step does not belong to the requested Context and Run")
    if run.configuration != configuration:
        raise ValueError("Workspace evidence requires the Run's frozen configuration")
    owner = state.record.context_id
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
    for operation, recorded_path, direction in step_recorded_file_operations(
        state, step_id
    ):
        path = posixpath.normpath(recorded_path)
        directions, operations = grouped.setdefault(path, ([], []))
        if direction is not None:
            projected = DashboardFileTouchDirection(direction.value)
            if projected not in directions:
                directions.append(projected)
        operations.append(operation.operation_id)
    rows = tuple(
        DashboardRecordedFileTouch(
            path=path,
            directions=tuple(directions),
            touch_count=len(operations),
            operation_ids=tuple(operations),
            location=recorded_file_location(path, boundaries),
        )
        for path, (directions, operations) in tuple(grouped.items())[
            :_MAX_TOUCHED_FILES
        ]
    )
    return DashboardWorkspaceEvidenceView(
        context_id=owner,
        run_id=run_id,
        step_id=step_id,
        cursor=encode_message_log_cursor(state.log_position),
        observed_at=observed_at,
        touched_files=rows,
        touched_file_count=len(grouped),
        touched_files_truncated=len(grouped) > len(rows),
        captured_changes=step_file_changes(state, step_id).changes,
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
