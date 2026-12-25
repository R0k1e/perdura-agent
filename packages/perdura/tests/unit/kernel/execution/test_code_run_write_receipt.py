"""Settled CodeRuns report bounded workspace writes, and first Inferences list initial paths."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.file_write_capture import (
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.workdir_snapshot import (
    WORKDIR_TRAVERSAL_ENTRY_CEILING,
    WorkdirChange,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
)
from perdura.app.code_run_submission import CodeSubmissionReceipt
from perdura.app.code_tool_loop import render_code_tool_result
from perdura.infra.runtime.sandbox.workdir_traversal import (
    walk_workdir,
    workdir_snapshot_delta,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunSettlement,
    InferenceAdmission,
    InferenceExecution,
)
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.context_tail import settlement_text
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT
from perdura.kernel.execution.inference_prompt import (
    InferenceFacts,
    RenderedInference,
    render_inference_prompt,
)
from perdura.kernel.execution.step_write_receipt import (
    WriteReceiptEntryKind,
    WriteReceiptObservationSource,
)
from perdura.kernel.execution.workdir_listing import (
    WORKDIR_LISTING_ENTRY_LIMIT,
    WORKDIR_LISTING_TOP_LEVEL_LIMIT,
    bound_workdir_listing,
)
from perdura.kernel.execution.write_receipt import (
    RECEIPT_RENDERED_CHARACTER_CAP,
    agent_visible_receipt,
    build_code_run_write_receipt,
)
from perdura.primitive.identities import MessageId, OperationId


def _capture(
    path: str,
    *,
    op: str = "open",
    op_id: str = "op-1",
    before_status: WriteContentCaptureStatus = WriteContentCaptureStatus.ABSENT,
    before_text: str | None = None,
    before_sha256: str | None = None,
    after_status: WriteContentCaptureStatus = WriteContentCaptureStatus.CAPTURED,
    after_text: str | None = "hello\n",
    after_sha256: str | None = None,
) -> CapturedFileWrite:
    return CapturedFileWrite(
        operation_id=OperationId(op_id),
        op_name=op,
        path=path,
        before_status=before_status,
        before_text=before_text,
        before_sha256=before_sha256,
        after_status=after_status,
        after_text=after_text,
        after_sha256=after_sha256,
    )


def test_python_and_shell_writes_join_into_one_receipt_and_ignore_noops(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("do not disclose\n", encoding="utf-8")
    (workspace / "keep.txt").write_text("same\n", encoding="utf-8")
    (workspace / "gone.txt").write_text("bye\n", encoding="utf-8")
    before = walk_workdir(str(workspace))

    # Simulated Python-captured create, unchanged rewrite, and out-of-workspace write;
    # plus shell-style traversal-only file, deletion, and skipped directory noise.
    (workspace / "created.md").write_text("# Report\nline 2\n", encoding="utf-8")
    (workspace / "keep.txt").write_text("same\n", encoding="utf-8")
    (workspace / "shell_out.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (workspace / "gone.txt").unlink()
    git_dir = workspace / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    perdura_dir = workspace / ".perdura"
    perdura_dir.mkdir()
    (perdura_dir / "internal.json").write_text("{}", encoding="utf-8")
    os.symlink(str(outside), str(workspace / "link_to_outside"))

    after = walk_workdir(str(workspace))
    delta = workdir_snapshot_delta(root=str(workspace), previous=before, current=after)
    captures = (
        _capture(
            str(workspace / "created.md"),
            op_id="op-create",
            after_text="# Report\nline 2\n",
            after_sha256="after-created",
        ),
        _capture(
            str(workspace / "keep.txt"),
            op_id="op-noop",
            before_status=WriteContentCaptureStatus.CAPTURED,
            before_text="same\n",
            before_sha256="same-hash",
            after_status=WriteContentCaptureStatus.CAPTURED,
            after_text="same\n",
            after_sha256="same-hash",
        ),
        _capture(
            str(outside),
            op_id="op-outside",
            after_text="do not disclose\n",
            after_sha256="secret-hash",
        ),
    )

    receipt = build_code_run_write_receipt(captures, delta)
    assert receipt is not None
    by_path = {entry.path: entry for entry in receipt.changed}
    assert set(by_path) == {
        "created.md",
        "shell_out.csv",
        "gone.txt",
        "link_to_outside",
    }
    assert by_path["created.md"].kind is WriteReceiptEntryKind.TEXT
    assert by_path["created.md"].observed_by is WriteReceiptObservationSource.CAPTURE
    assert by_path["shell_out.csv"].kind is WriteReceiptEntryKind.UNCAPTURED
    assert (
        by_path["shell_out.csv"].observed_by is WriteReceiptObservationSource.TRAVERSAL
    )
    assert by_path["gone.txt"].kind is WriteReceiptEntryKind.REMOVED
    assert "keep.txt" not in by_path
    assert not any(".git" in p or ".perdura" in p for p in by_path)
    visible = agent_visible_receipt(receipt)
    assert "do not disclose" not in json.dumps(visible)
    assert "outside-secret.txt" not in json.dumps(visible)


def test_ten_thousand_changed_files_stay_bounded_with_exact_count() -> None:
    changes = tuple(
        WorkdirChange(
            relative_path=f"batch_{index // 500}/file_{index:05d}.txt",
            kind=WorkdirChangeKind.FILE_ADDED,
            size_bytes=128,
        )
        for index in range(10_000)
    )
    delta = WorkdirSnapshotDelta(
        root="/workspace",
        available=True,
        truncated=False,
        changes=changes,
    )

    receipt = build_code_run_write_receipt((), delta)
    assert receipt is not None
    assert receipt.counts.changed_total == 10_000
    assert receipt.counts.by_kind.uncaptured == 10_000
    assert receipt.truncated is True
    assert 0 < len(receipt.changed) < 10_000
    assert len(receipt.changed) + receipt.paths_not_listed == 10_000
    rendered = json.dumps(agent_visible_receipt(receipt), ensure_ascii=False)
    assert len(rendered) <= RECEIPT_RENDERED_CHARACTER_CAP


def test_walk_workdir_stops_at_ceiling_and_bounds_first_inference_listing(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for index in range(WORKDIR_LISTING_TOP_LEVEL_LIMIT + 10):
        (workspace / f"top_{index:02d}.txt").write_text("x", encoding="utf-8")
    folder = workspace / "a_folder"
    folder.mkdir()
    for index in range(WORKDIR_LISTING_ENTRY_LIMIT + 5):
        (folder / f"item_{index:02d}.txt").write_text("y", encoding="utf-8")
    deep = folder / "a_nested" / "deep"
    deep.mkdir(parents=True)
    (deep / "leaf.txt").write_text("z", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("hidden", encoding="utf-8")

    snapshot = walk_workdir(str(workspace))
    assert not any(path.startswith(".git") for path in snapshot.files)
    assert (
        len(snapshot.files) + len(snapshot.directories)
        <= WORKDIR_TRAVERSAL_ENTRY_CEILING
    )

    listing = bound_workdir_listing(
        files=snapshot.files.keys(),
        directories=snapshot.directories,
        truncated=snapshot.truncated,
    )
    listed_paths = [entry.path for entry in listing.entries]
    assert "a_folder/" in listed_paths
    assert "a_folder/a_nested/" in listed_paths
    assert "a_folder/a_nested/deep/leaf.txt" not in listed_paths
    assert listing.entries_not_listed > 0


async def _rendered(
    context: LivedContext, admission: InferenceAdmission, **asked: object
) -> RenderedInference:
    def render(rows):
        return render_inference_prompt(
            rows,
            InferenceExecution(
                admission=admission,
                configuration=kept_configuration(rows, admission.configuration_ref),
            ),
            admission.origin,
            **asked,
        )

    return await context.store.read(render)


@pytest.mark.anyio
async def test_write_receipt_reaches_settlement_row_tail_and_tool_result(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        admission = await context.answers(await context.hears("Write report.md"))
        claim = await context.runs("r_write", admission, code="pass")
        delta = WorkdirSnapshotDelta(
            root="/workspace",
            available=True,
            changes=(
                WorkdirChange(
                    relative_path="report.md",
                    kind=WorkdirChangeKind.FILE_ADDED,
                    size_bytes=42,
                ),
            ),
        )
        receipt = build_code_run_write_receipt((), delta)
        assert receipt is not None
        await context.ends(claim, write_receipt=receipt)

        stored = await context.store.read(
            lambda rows: rows.get(CODE_RUN_SETTLEMENT, "r_write")
        )
        assert isinstance(stored, CodeRunSettlement)
        assert stored.write_receipt == receipt
        assert "report.md" in settlement_text(stored)

        tool_result = render_code_tool_result(
            CodeSubmissionReceipt(
                code_run_id=CodeRunId("r_write"),
                message_id=MessageId("m-submit"),
                call_id="call-1",
                wait_seconds=30.0,
            ),
            stored,
        )
        assert isinstance(tool_result, str)
        payload = json.loads(tool_result)
        assert payload["files_changed"]["counts"]["changed_total"] == 1
        assert payload["files_changed"]["changed"][0]["path"] == "report.md"
    finally:
        await context.close()


@pytest.mark.anyio
async def test_first_inference_lists_workspace_paths_and_later_inference_omits_them(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        listing = bound_workdir_listing(
            files=("notes.md", "data/input.csv"),
            directories=("data",),
            truncated=False,
        )
        facts = InferenceFacts(initial_workspace=listing)
        first = await context.answers(await context.hears("Start"))
        first_rendered = await _rendered(context, first, facts=facts)
        assert first_rendered.snapshot.context_segments is not None
        first_state = first_rendered.snapshot.context_segments.volatile
        assert "[workspace_files]" in first_state
        assert "notes.md" in first_state
        assert "data/" in first_state
        assert "data/input.csv" in first_state

        claim = await context.runs("r_step1", first, code="1")
        await context.concludes(first, turn=1)
        await context.ends(claim)
        second = await context.answers(await context.hears("Continue"))
        second_rendered = await _rendered(context, second, facts=facts)
        assert second_rendered.snapshot.context_segments is not None
        second_state = second_rendered.snapshot.context_segments.volatile
        assert "[workspace_files]" not in second_state
    finally:
        await context.close()
