"""Settled CodeRuns report bounded workspace writes, and first Inferences list initial paths."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.file_write_capture import (
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.app.code_run_submission import CodeSubmissionReceipt
from perdura.app.code_tool_loop import render_code_tool_result
from perdura.infra.runtime.sandbox import code_run_flow, workdir_traversal
from perdura.infra.runtime.sandbox.code_run_flow import (
    CodeRunHost,
    cancel_code_run,
    start_code_run,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.sandbox_channel import SandboxChannelWriter
from perdura.infra.runtime.sandbox.workdir_traversal import (
    WorkdirSnapshot,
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
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
)
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.execution.workdir_listing import (
    WORKDIR_LISTING_ENTRY_LIMIT,
    WORKDIR_LISTING_TOP_LEVEL_LIMIT,
    bound_workdir_listing,
)
from perdura.kernel.execution.workspace_changes import (
    WORKDIR_TRAVERSAL_ENTRY_CEILING,
    WORKSPACE_CHANGES_CHAR_CAP,
    WorkdirChange,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
    WorkspaceChangeKind,
    WorkspaceChanges,
    build_workspace_changes,
    render_workspace_changes,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OperationId,
    RunId,
)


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

    changes = build_workspace_changes(captures, delta)
    assert changes is not None
    by_path = {entry.path: entry for entry in changes.entries}
    assert set(by_path) == {
        "created.md",
        "shell_out.csv",
        "gone.txt",
        "link_to_outside",
    }
    assert by_path["created.md"].kind is WorkspaceChangeKind.ADDED
    assert by_path["shell_out.csv"].kind is WorkspaceChangeKind.ADDED
    assert by_path["gone.txt"].kind is WorkspaceChangeKind.REMOVED
    assert changes.added == 3
    assert changes.removed == 1
    assert "keep.txt" not in by_path
    assert not any(".git" in p or ".perdura" in p for p in by_path)
    rendered = render_workspace_changes(changes)
    assert "do not disclose" not in rendered
    assert "outside-secret.txt" not in rendered
    assert "# Report" not in rendered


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

    changes = build_workspace_changes((), delta)
    assert changes is not None
    assert changes.added == 10_000
    assert 0 < len(changes.entries) < 10_000
    assert len(changes.entries) + changes.omitted == 10_000
    rendered = render_workspace_changes(changes)
    assert "10000 added" in rendered
    assert f"+{changes.omitted} more" in rendered
    assert len(rendered) <= WORKSPACE_CHANGES_CHAR_CAP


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
        changes = build_workspace_changes((), delta)
        assert changes is not None
        await context.ends(claim, workspace_changes=changes)

        stored = await context.store.read(
            lambda rows: rows.get(CODE_RUN_SETTLEMENT, "r_write")
        )
        assert isinstance(stored, CodeRunSettlement)
        assert stored.workspace_changes == changes
        assert isinstance(stored.workspace_changes, WorkspaceChanges)
        tail = settlement_text(stored)
        assert "changed while this code ran: 1 added (report.md added 42B)" in tail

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
        assert "files_changed" not in payload
        summary = payload["changed_while_this_code_ran"]
        assert isinstance(summary, str)
        assert summary == "1 added (report.md added 42B)"
        assert len(summary) <= WORKSPACE_CHANGES_CHAR_CAP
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


class _RecordingChannelWriter(SandboxChannelWriter):
    """Capture framed sandbox results in memory for direct CodeRun flow tests."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._waiters: dict[str, asyncio.Future[dict[str, object]]] = {}
        self._reports: dict[str, dict[str, object]] = {}

    def put(
        self, message: list[bytes | memoryview] | tuple[bytes | memoryview, ...]
    ) -> None:
        header_and_json = bytes(message[0])
        report = json.loads(header_and_json[16:].decode("utf-8"))
        token = str(report["submission_token"])
        self._reports[token] = report
        waiter = self._waiters.pop(token, None)
        if waiter is not None and not waiter.done():
            waiter.set_result(report)

    def flush(self) -> None:
        return None

    async def wait_for(self, token: str) -> dict[str, object]:
        if token in self._reports:
            return self._reports[token]
        future: asyncio.Future[dict[str, object]] = self._loop.create_future()
        self._waiters[token] = future
        return await asyncio.wait_for(future, timeout=5.0)


@contextmanager
def _sandbox_code_run_harness(
    tmp_path: Path,
    *,
    workdir: Path | None = None,
) -> Iterator[
    tuple[
        SandboxProcessContext,
        _RecordingChannelWriter,
        dict[str, object],
        Path,
    ]
]:
    loop = asyncio.get_running_loop()
    workspace = workdir or (tmp_path / "workspace")
    workspace.mkdir(parents=True, exist_ok=True)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    writer = _RecordingChannelWriter(loop)
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(workspace),
        context_id=ContextId("ctx-flow"),
        run_id=RunId("run-flow"),
        runtime_identity="test-sandbox",
        runtime_artifacts_root=str(artifacts),
        channel_writer=writer,
    )
    ns: dict[str, object] = {}
    previous_stdout = sys.stdout
    previous_stderr = sys.stderr
    previous_factory = loop.get_task_factory()
    try:
        yield ctx, writer, ns, workspace
    finally:
        host = ctx.code_run_host
        if isinstance(host, CodeRunHost):
            host.stop_monitor.set()
            if host.monitor is not None:
                host.monitor.join(timeout=2.0)
            if host.stacks is not None:
                host.stacks.close()
        sys.stdout = previous_stdout
        sys.stderr = previous_stderr
        loop.set_task_factory(previous_factory)


def _start_flow_run(
    ctx: SandboxProcessContext,
    ns: dict[str, object],
    workspace: Path,
    *,
    token: str,
    code: str,
) -> None:
    binding = CodeRunContextBinding(
        context_id=ctx.context_id,
        instructions="Test workspace changes",
        workspace=workspace,
        agentdir=workspace.parent / "agentdir",
        userdir=workspace.parent / "userdir",
        dashboard_channel_id=ChannelId("ch-dashboard"),
        code_run_id=token,
    )
    preparation = CodeRuntimePreparation(
        args=PythonValueGraph(payload=dump_namespace({}))
    )
    encoded = dump_namespace({"preparation": preparation, "context": binding})
    start_code_run(
        {"submission_token": token, "code": code, "attachments": [encoded]},
        ctx,
        ns,
        asyncio.get_running_loop(),
    )


@pytest.mark.anyio
async def test_file_written_between_code_runs_is_not_reported_by_next_run(
    tmp_path: Path,
) -> None:
    with _sandbox_code_run_harness(tmp_path) as (ctx, writer, ns, workspace):
        _start_flow_run(ctx, ns, workspace, token="r_first", code="1\n")
        first = await writer.wait_for("r_first")
        assert first["exit"] == "succeeded"

        # A person, child Agent, or background process writes between CodeRuns.
        (workspace / "written_between.txt").write_text("external\n", encoding="utf-8")

        _start_flow_run(ctx, ns, workspace, token="r_second", code="2\n")
        second = await writer.wait_for("r_second")
        assert second["exit"] == "succeeded"
        assert second.get("workspace_changes") is None


@pytest.mark.anyio
async def test_overlapping_code_runs_report_changes_while_each_ran(
    tmp_path: Path,
) -> None:
    with _sandbox_code_run_harness(tmp_path) as (ctx, writer, ns, workspace):
        started_a = asyncio.Event()
        release_a = asyncio.Event()

        def captured_write(name: str, text: str) -> None:
            target = workspace / name
            target.write_text(text, encoding="utf-8")
            ctx.record_completed_write(
                op_name="open_write",
                path=str(target.resolve()),
                before_status=WriteContentCaptureStatus.ABSENT,
                before_text=None,
                before_sha256=None,
                after_status=WriteContentCaptureStatus.CAPTURED,
                after_text=text,
                after_sha256=f"sha-{name}",
            )

        ns.update(
            {
                "started_a": started_a,
                "release_a": release_a,
                "captured_write": captured_write,
                "workspace_path": workspace,
            }
        )
        _start_flow_run(
            ctx,
            ns,
            workspace,
            token="r_overlap_a",
            code=(
                'captured_write("from_a.txt", "alpha\\n")\n'
                "started_a.set()\n"
                "await release_a.wait()\n"
            ),
        )
        await asyncio.wait_for(started_a.wait(), timeout=5.0)
        _start_flow_run(
            ctx,
            ns,
            workspace,
            token="r_overlap_b",
            code=(
                'captured_write("from_b.txt", "beta\\n")\n'
                '(workspace_path / "walk_only.txt").write_text("shared\\n", encoding="utf-8")\n'
            ),
        )
        report_b = await writer.wait_for("r_overlap_b")
        release_a.set()
        report_a = await writer.wait_for("r_overlap_a")

        changes_a = report_a["workspace_changes"]
        changes_b = report_b["workspace_changes"]
        assert isinstance(changes_a, dict)
        assert isinstance(changes_b, dict)
        paths_a = {entry["path"] for entry in changes_a["entries"]}
        paths_b = {entry["path"] for entry in changes_b["entries"]}
        assert {"from_a.txt", "from_b.txt", "walk_only.txt"} <= paths_a
        assert paths_b == {"from_b.txt", "walk_only.txt"}


@pytest.mark.anyio
async def test_shell_write_is_reported_under_changed_while_this_code_ran(
    tmp_path: Path,
) -> None:
    with _sandbox_code_run_harness(tmp_path) as (ctx, writer, ns, workspace):
        ns["subprocess"] = subprocess
        ns["workspace_str"] = str(workspace)
        _start_flow_run(
            ctx,
            ns,
            workspace,
            token="r_shell",
            code=(
                'subprocess.run(["sh", "-c", "printf \'from shell\\n\' > shell_only.txt"], '
                "cwd=workspace_str, check=True)\n"
            ),
        )
        report = await writer.wait_for("r_shell")
        assert report["exit"] == "succeeded"
        changes = report["workspace_changes"]
        assert isinstance(changes, dict)
        paths = {entry["path"] for entry in changes["entries"]}
        assert paths == {"shell_only.txt"}


@pytest.mark.anyio
async def test_changes_that_could_not_be_read_are_told_as_unknown(
    tmp_path: Path,
) -> None:
    with _sandbox_code_run_harness(tmp_path) as (ctx, writer, ns, workspace):
        armed = [True]
        ns.update({"workspace_path": workspace, "armed": armed})
        _start_flow_run(
            ctx,
            ns,
            workspace,
            token="r_unread",
            code=(
                '(workspace_path / "written.txt").write_text("new")\n'
                "class Hostile:\n"
                "    @property\n"
                "    def __class__(self):\n"
                "        if armed:\n"
                "            raise RuntimeError('no class')\n"
                "        return Hostile\n"
                "hostile = Hostile()\n"
                "None\n"
            ),
        )
        report = await writer.wait_for("r_unread")
        # The test run itself looks at every living object when it ends.
        armed.clear()
    assert report["exit"] == "succeeded"
    assert (
        render_workspace_changes(
            WorkspaceChanges.model_validate(report["workspace_changes"])
        )
        == "workspace could not be compared fully"
    )


def test_truncated_walk_invents_no_additions_or_removals_and_reports_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workdir_traversal, "WORKDIR_TRAVERSAL_ENTRY_CEILING", 20)
    workspace = tmp_path / "large_workspace"
    workspace.mkdir()
    for index in range(1, 26):
        (workspace / f"item_{index:03d}.txt").write_text(
            f"v1-{index}\n", encoding="utf-8"
        )

    before = walk_workdir(str(workspace))
    assert before.truncated is True

    # Adding one new file early in the order pushes a previously seen file past
    # the entry ceiling on the second walk.
    (workspace / "000_early.txt").write_text("early\n", encoding="utf-8")
    after_only_early = walk_workdir(str(workspace))
    assert after_only_early.truncated is True

    delta_only_early = workdir_snapshot_delta(
        root=str(workspace), previous=before, current=after_only_early
    )
    assert delta_only_early.truncated is True
    assert delta_only_early.changes == ()
    changes_only_early = build_workspace_changes((), delta_only_early)
    assert changes_only_early is not None
    assert changes_only_early.entries == ()
    assert changes_only_early.incomplete is True
    assert "could not be compared fully" in render_workspace_changes(changes_only_early)

    # Modifying a file seen by both walks plus a captured Python write still
    # reports both without inventing removed files from the shifted tail.
    (workspace / "item_001.txt").write_text("updated-content\n", encoding="utf-8")
    captured_path = workspace / "captured_new.txt"
    captured_path.write_text("from python\n", encoding="utf-8")
    after_modified = walk_workdir(str(workspace))
    delta_modified = workdir_snapshot_delta(
        root=str(workspace), previous=before, current=after_modified
    )
    assert [change.relative_path for change in delta_modified.changes] == [
        "item_001.txt"
    ]
    assert delta_modified.changes[0].kind is WorkdirChangeKind.FILE_MODIFIED
    changes = build_workspace_changes(
        (
            _capture(
                os.path.realpath(str(captured_path)),
                op_id="op-cap",
                after_text="from python\n",
                after_sha256="sha-cap",
            ),
        ),
        delta_modified,
    )
    assert changes is not None
    assert {entry.path for entry in changes.entries} == {
        "item_001.txt",
        "captured_new.txt",
    }
    assert changes.incomplete is True
    assert "could not be compared fully" in render_workspace_changes(changes)


@pytest.mark.anyio
async def test_walk_workdir_runs_in_worker_thread_without_blocking_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    observed_threads: list[int] = []
    real_walk = workdir_traversal.walk_workdir

    def recording_walk(root: str) -> workdir_traversal.WorkdirSnapshot:
        observed_threads.append(threading.get_ident())
        return real_walk(root)

    monkeypatch.setattr(code_run_flow, "walk_workdir", recording_walk)

    with _sandbox_code_run_harness(tmp_path) as (ctx, writer, ns, workspace):
        _start_flow_run(ctx, ns, workspace, token="r_thread", code="1 + 1\n")
        report = await writer.wait_for("r_thread")
        assert report["exit"] == "succeeded"

    assert len(observed_threads) == 2
    assert all(thread_id != loop_thread for thread_id in observed_threads)


@pytest.mark.anyio
async def test_workspace_reached_through_symlink_resolves_root_and_joins_captured_writes(
    tmp_path: Path,
) -> None:
    real_workspace = tmp_path / "real_workspace"
    real_workspace.mkdir()
    (real_workspace / "unchanged.txt").write_text("same\n", encoding="utf-8")
    symlink_workspace = tmp_path / "link_workspace"
    os.symlink(str(real_workspace), str(symlink_workspace))

    with _sandbox_code_run_harness(tmp_path, workdir=symlink_workspace) as (
        ctx,
        writer,
        ns,
        workspace,
    ):

        def captured_rewrite(name: str, before_text: str | None, text: str) -> None:
            target = workspace / name
            target.write_text(text, encoding="utf-8")
            # Python write capture records the realpath of the written file.
            ctx.record_completed_write(
                op_name="open_write",
                path=os.path.realpath(str(target)),
                before_status=(
                    WriteContentCaptureStatus.ABSENT
                    if before_text is None
                    else WriteContentCaptureStatus.CAPTURED
                ),
                before_text=before_text,
                before_sha256=None if before_text is None else "sha-same",
                after_status=WriteContentCaptureStatus.CAPTURED,
                after_text=text,
                after_sha256="sha-same" if before_text == text else f"sha-{name}",
            )

        ns["captured_rewrite"] = captured_rewrite
        _start_flow_run(
            ctx,
            ns,
            workspace,
            token="r_symlink",
            code=(
                'captured_rewrite("unchanged.txt", "same\\n", "same\\n")\n'
                'captured_rewrite("note.txt", None, "hello through symlink\\n")\n'
            ),
        )
        report = await writer.wait_for("r_symlink")
        assert report["exit"] == "succeeded"
        changes = report["workspace_changes"]
        assert isinstance(changes, dict)
        by_path = {entry["path"]: entry for entry in changes["entries"]}
        # Unchanged rewrite was recognized via resolved root and suppressed;
        # created file joined cleanly as added.
        assert set(by_path) == {"note.txt"}
        assert by_path["note.txt"]["kind"] == "added"
        assert by_path["note.txt"]["size_bytes"] == len("hello through symlink\n")


def test_rendered_workspace_changes_drops_samples_and_stays_within_1000_chars(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    before = walk_workdir(str(workspace))
    sample_body = "UNIQUE_SAMPLE_BODY_MUST_NOT_APPEAR\n" * 10
    (workspace / "created.md").write_text(sample_body, encoding="utf-8")
    (workspace / "sub").mkdir()
    after = walk_workdir(str(workspace))
    delta = workdir_snapshot_delta(root=str(workspace), previous=before, current=after)
    captures = (
        _capture(
            os.path.realpath(str(workspace / "created.md")),
            op_id="op-sample",
            after_text=sample_body,
            after_sha256="sha-sample",
        ),
    )
    changes = build_workspace_changes(captures, delta)
    assert changes is not None
    rendered = render_workspace_changes(changes)
    assert "UNIQUE_SAMPLE_BODY_MUST_NOT_APPEAR" not in rendered
    assert "1 added, 1 directory" in rendered
    assert f"created.md added {len(sample_body)}B" in rendered
    assert "sub/ directory" in rendered
    assert len(rendered) <= WORKSPACE_CHANGES_CHAR_CAP


@pytest.mark.anyio
async def test_cancel_during_first_walk_settles_as_ordinary_cancelled_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    in_first_walk = threading.Event()
    release_first_walk = threading.Event()
    real_walk = workdir_traversal.walk_workdir
    calls = 0

    def blocking_first_walk(root: str) -> workdir_traversal.WorkdirSnapshot:
        nonlocal calls
        calls += 1
        if calls == 1:
            in_first_walk.set()
            release_first_walk.wait(timeout=5.0)
        return real_walk(root)

    monkeypatch.setattr(code_run_flow, "walk_workdir", blocking_first_walk)

    with _sandbox_code_run_harness(tmp_path) as (ctx, writer, ns, workspace):
        ran: list[str] = []
        ns["ran"] = ran
        _start_flow_run(
            ctx,
            ns,
            workspace,
            token="r_cancel_first",
            code='ran.append("executed")\n"done"\n',
        )
        assert await asyncio.to_thread(in_first_walk.wait, 5.0)
        cancel_code_run(
            {"submission_token": "r_cancel_first"},
            ctx,
            ns,
            asyncio.get_running_loop(),
        )
        release_first_walk.set()
        report = await writer.wait_for("r_cancel_first")

    assert report["exit"] == "cancelled"
    assert report["detail"] == "The CodeRun was cancelled"
    assert "namespace_reads" in report
    assert ran == []


@pytest.mark.anyio
async def test_cancel_during_closing_walk_preserves_succeeded_value_and_file_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    in_closing_walk = threading.Event()
    release_closing_walk = threading.Event()
    real_walk = workdir_traversal.walk_workdir
    calls = 0

    def blocking_closing_walk(root: str) -> workdir_traversal.WorkdirSnapshot:
        nonlocal calls
        calls += 1
        if calls == 2:
            in_closing_walk.set()
            release_closing_walk.wait(timeout=5.0)
        return real_walk(root)

    monkeypatch.setattr(code_run_flow, "walk_workdir", blocking_closing_walk)

    with _sandbox_code_run_harness(tmp_path) as (ctx, writer, ns, workspace):

        def captured_write(name: str, text: str) -> None:
            target = workspace / name
            target.write_text(text, encoding="utf-8")
            ctx.record_completed_write(
                op_name="open_write",
                path=os.path.realpath(str(target)),
                before_status=WriteContentCaptureStatus.ABSENT,
                before_text=None,
                before_sha256=None,
                after_status=WriteContentCaptureStatus.CAPTURED,
                after_text=text,
                after_sha256=f"sha-{name}",
            )

        ns["captured_write"] = captured_write
        _start_flow_run(
            ctx,
            ns,
            workspace,
            token="r_cancel_close",
            code='captured_write("result.txt", "saved\\n")\n"finished-value"\n',
        )
        assert await asyncio.to_thread(in_closing_walk.wait, 5.0)
        cancel_code_run(
            {"submission_token": "r_cancel_close"},
            ctx,
            ns,
            asyncio.get_running_loop(),
        )
        # Also deliver a direct task cancellation to verify the closing walk is shielded.
        for task in asyncio.all_tasks():
            if task.get_name() == "code-run:r_cancel_close":
                task.cancel()
        release_closing_walk.set()
        report = await writer.wait_for("r_cancel_close")

    assert report["exit"] == "succeeded"
    assert report["value_excerpt"] == "'finished-value'"
    file_writes = report["file_writes"]
    assert isinstance(file_writes, list) and len(file_writes) == 1
    assert str(file_writes[0]["path"]).endswith("result.txt")
    assert "namespace_reads" in report
    changes = report["workspace_changes"]
    assert isinstance(changes, dict)
    assert [entry["path"] for entry in changes["entries"]] == ["result.txt"]


def test_a_loop_that_closes_during_the_closing_walk_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = threading.Event(), threading.Event()

    def held_walk(root: str) -> WorkdirSnapshot:
        started.set()
        release.wait()
        return WorkdirSnapshot()

    monkeypatch.setattr(code_run_flow, "walk_workdir", held_walk)

    async def closes_early() -> None:
        walk = asyncio.create_task(code_run_flow.walk_workdir_to_its_end("."))
        await asyncio.to_thread(started.wait)
        assert not walk.done()
        threading.Timer(0.1, release.set).start()

    host = threading.Thread(target=lambda: asyncio.run(closes_early()), daemon=True)
    host.start()
    host.join(timeout=10)
    assert not host.is_alive()
