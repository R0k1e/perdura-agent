"""Every committed sandbox write ledgers a captured write.

Every write entry point in `patches.py` -- `_sandboxed_open`,
`_sandboxed_os_open`, `_sandboxed_unlink`, `_sandboxed_rename`,
`_sandboxed_replace`, `_sandboxed_rmdir`, `_sandboxed_rmtree` -- must, once it
commits, ledger a captured write operation named in `_FILE_WRITE_OPS`. These
are behavior tests over the real, installed patches (not the private builder
functions): each test drives the actual patched `open`/`os.*`/`shutil.rmtree`
call an Agent's Python code would make, then reads
`SandboxProcessContext.resolved_step_file_writes()` -- the same accessor
`code_run_flow.py` calls once per CodeRun, when it reports.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import os
import shutil
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from helpers.file_surface import restore_file_surface, snapshot_file_surface
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.file_write_capture import (
    CAPTURED_FILE_WRITE_OPS,
    FILE_WRITE_OP_OPEN_WRITE,
    FILE_WRITE_OP_OS_REPLACE,
    FILE_WRITE_OP_OS_TRUNCATE,
    FILE_WRITE_OP_RENAME,
    FILE_WRITE_OP_RMDIR,
    FILE_WRITE_OP_RMTREE,
    FILE_WRITE_OP_UNLINK,
    GroundedWriteGrant,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox.patches import (
    install_patches,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.config import SecurityConfig
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
)
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq


def _patch_config(workdir: Path, task_id: str) -> dict[str, object]:
    security_config = SecurityConfig()
    return build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=security_config,
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=security_config.rlimit_as_mb,
            rlimit_cpu_seconds=security_config.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("sandbox-context"),
        run_id=RunId(task_id),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir.resolve()),),
            file_write_roots=(str(workdir.resolve()),),
        ),
        process_boundary_guarantees=(),
    )


@pytest.fixture
def agent_ctx(tmp_path: Path) -> Iterator[SandboxProcessContext]:
    """A real installed patch surface. `in_agent_exec` starts False so a test's
    own fixture-file setup (`Path.write_text`, which itself opens in write
    mode) is not mistaken for the Agent write under test; each test flips it
    on right before the call it actually means to exercise.
    """
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("w3c"),
        runtime_identity="sandbox-lease",
    )
    originals = snapshot_file_surface()
    # MANAGED_PROCESS-shaped config (no FILESYSTEM_ISOLATION guarantee) so
    # the Python confinement -- and therefore write capture -- installs.
    install_patches(_patch_config(tmp_path, "w3c"), ctx)
    ctx.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        first_operation_ordinal=2,
    )
    try:
        yield ctx
    finally:
        restore_file_surface(originals)


def _one_write(ctx: SandboxProcessContext) -> dict[str, object]:
    resolved = ctx.resolved_step_file_writes()
    assert len(resolved) == 1, resolved
    return resolved[0]


def test_sandboxed_open_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "report.txt"
    agent_ctx.in_agent_exec = True
    assert agent_ctx.write_capture_active() is True
    with builtins.open(path, "w") as handle:
        handle.write("hello")

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_OPEN_WRITE
    assert file_operation_direction(entry["op_name"]) is FileOperationDirection.WRITE
    assert entry["before_status"] == "absent"
    assert entry["after_status"] == "captured"
    assert entry["after_text"] == "hello"


def test_existing_write_is_rejected_before_open_without_grounding(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "existing.txt"
    path.write_text("before", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(())
    assert (
        agent_ctx.capture_write_before(str(path.resolve())).status.value == "captured"
    )
    agent_ctx.in_agent_exec = True
    assert agent_ctx.write_capture_active() is True

    with pytest.raises(PermissionError):
        with builtins.open(path, "w") as handle:
            handle.write("must not happen")

    assert path.read_text(encoding="utf-8") == "before"
    assert agent_ctx.resolved_step_file_writes() == []


def test_existing_write_is_allowed_for_current_grounding_grant(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "existing.txt"
    path.write_text("before", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(
        (GroundedWriteGrant(path=str(path.resolve()), sha256=sha256_hex("before")),)
    )
    agent_ctx.in_agent_exec = True

    with builtins.open(path, "w") as handle:
        handle.write("after")

    assert path.read_text(encoding="utf-8") == "after"


def test_register_grounded_write_grant_allows_same_task_overwrite(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "wiki-concept.md"
    path.write_text("before", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(())
    agent_ctx.register_grounded_write_grant(
        path=str(path.resolve()), sha256=sha256_hex("before")
    )
    agent_ctx.in_agent_exec = True

    with builtins.open(path, "w") as handle:
        handle.write("after")

    assert path.read_text(encoding="utf-8") == "after"


def test_new_code_binding_preserves_a_resident_read_grant(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "observed.txt"
    path.write_bytes(b"live")
    agent_ctx.extend_grounded_write_grants(())
    agent_ctx.in_agent_exec = True
    assert path.read_bytes() == b"live"

    # A concurrent CodeRun's binding can precede the commit of that read.
    agent_ctx.extend_grounded_write_grants(())
    path.write_bytes(b"edited")
    assert path.read_bytes() == b"edited"


def test_sandboxed_open_read_mode_ledgers_nothing(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "existing.txt"
    path.write_text("already here", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    with builtins.open(path) as handle:
        handle.read()

    assert agent_ctx.resolved_step_file_writes() == []


def test_sandboxed_fileio_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """WRITE-GROUNDING-004: `io.FileIO` ledgers on the same terms as `open`."""
    path = tmp_path / "fileio_report.txt"
    agent_ctx.in_agent_exec = True
    handle = io.FileIO(path, "w")
    try:
        handle.write(b"hello fileio")
    finally:
        handle.close()

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_OPEN_WRITE
    assert file_operation_direction(entry["op_name"]) is FileOperationDirection.WRITE
    assert entry["before_status"] == "absent"
    assert entry["after_status"] == "captured"
    assert entry["after_text"] == "hello fileio"


def test_sandboxed_fileio_existing_write_is_rejected_before_open_without_grounding(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """WRITE-GROUNDING-004: `io.FileIO(path, mode with "w")` on an unobserved
    existing file is refused on the same terms as `open(path, mode with "w")`.
    """
    path = tmp_path / "fileio_existing.txt"
    path.write_text("before", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(())
    agent_ctx.in_agent_exec = True

    with pytest.raises(PermissionError):
        io.FileIO(path, "w")

    assert path.read_text(encoding="utf-8") == "before"
    assert agent_ctx.resolved_step_file_writes() == []


def test_sandboxed_os_open_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "raw.txt"
    agent_ctx.in_agent_exec = True
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT)
    try:
        os.write(fd, b"raw content")
    finally:
        os.close(fd)

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_OPEN_WRITE
    assert entry["before_status"] == "absent"
    assert entry["after_status"] == "captured"
    assert entry["after_text"] == "raw content"


def test_sandboxed_unlink_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "to_delete.txt"
    path.write_text("gone soon", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    os.unlink(str(path))

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_UNLINK
    assert entry["before_status"] == "captured"
    assert entry["before_text"] == "gone soon"
    assert entry["after_status"] == "absent"


def test_take_resolved_writes_for_early_carry_returns_a_resolved_entry_once(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """An already-resolved entry is eligible for early carry, once.

    `os.unlink` resolves synchronously (`record_completed_write`), unlike an
    `open()` write, which stays pending until Step end.
    """
    path = tmp_path / "to_delete.txt"
    path.write_text("gone soon", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    os.unlink(str(path))

    first_carry = agent_ctx.take_resolved_writes_for_early_carry()
    assert len(first_carry) == 1
    assert first_carry[0]["op_name"] == FILE_WRITE_OP_UNLINK
    assert first_carry[0]["after_status"] == "absent"

    # A later call in the same Step never resends the same entry.
    assert agent_ctx.take_resolved_writes_for_early_carry() == []


def test_a_still_pending_write_is_never_carried_early(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """A still-open write is never carried; it awaits Step end."""
    path = tmp_path / "raw.txt"

    agent_ctx.in_agent_exec = True
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT)
    try:
        os.write(fd, b"raw content")
    finally:
        os.close(fd)
    # `os.open`'s write-mode capture stays pending (`record_pending_write`)
    # until `resolved_step_file_writes` reads its after-content at Step end.

    assert agent_ctx.take_resolved_writes_for_early_carry() == []

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_OPEN_WRITE
    assert entry["after_status"] == "captured"


def test_a_write_carried_early_is_excluded_from_the_step_end_flush(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """A write already carried early crosses to the Host exactly once.

    Without this exclusion, `resolved_step_file_writes` -- and therefore the
    once-per-Step `step_captured_write_messages` path -- would re-emit a
    `SYSCALL_REQUESTED` Message for an operation id the Host already
    committed via the early-carry path, which the syscall reducer refuses as
    a duplicate request rather than silently accepting. The realistic case is
    mixed: one write rides an early message, a later one does not and is
    finalized normally at Step end -- only the second should ever reach the
    once-per-Step flush.
    """
    carried_path = tmp_path / "carried.txt"
    carried_path.write_text("carried", encoding="utf-8")
    uncarried_path = tmp_path / "uncarried.txt"
    uncarried_path.write_text("uncarried", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    os.unlink(str(carried_path))

    carried = agent_ctx.take_resolved_writes_for_early_carry()
    assert len(carried) == 1
    # The early-carry offer excludes the entry from ever reaching Step end.
    assert agent_ctx.resolved_step_file_writes() == []

    os.unlink(str(uncarried_path))

    # A write that resolved after the last early-carry offer still reaches
    # the Host normally, at Step end.
    resolved = agent_ctx.resolved_step_file_writes()
    assert len(resolved) == 1
    assert resolved[0]["op_name"] == FILE_WRITE_OP_UNLINK
    assert resolved[0]["before_status"] == "captured"


def test_sandboxed_rename_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    src = tmp_path / "source.txt"
    dst = tmp_path / "destination.txt"
    src.write_text("moved content", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    os.rename(str(src), str(dst))

    resolved = agent_ctx.resolved_step_file_writes()
    # Two entries: the destination write (this test's own assertions) and the
    # source's own disappearance fact, covered separately by
    # test_sandboxed_rename_also_records_the_source_disappearing.
    assert len(resolved) == 2, resolved
    entry = next(e for e in resolved if e["path"] == str(dst))
    assert entry["op_name"] == FILE_WRITE_OP_RENAME
    assert entry["path"] == str(dst)
    assert entry["before_status"] == "absent"
    assert entry["after_status"] == "captured"
    assert entry["after_text"] == "moved content"


def test_sandboxed_replace_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    src = tmp_path / "source2.txt"
    dst = tmp_path / "destination2.txt"
    src.write_text("replaced content", encoding="utf-8")
    dst.write_text("old destination", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    os.replace(str(src), str(dst))

    resolved = agent_ctx.resolved_step_file_writes()
    # Two entries: the destination write (this test's own assertions) and the
    # source's own disappearance fact, covered separately by
    # test_sandboxed_replace_also_records_the_source_disappearing.
    assert len(resolved) == 2, resolved
    entry = next(e for e in resolved if e["path"] == str(dst))
    assert entry["op_name"] == FILE_WRITE_OP_OS_REPLACE
    assert entry["before_status"] == "captured"
    assert entry["before_text"] == "old destination"
    assert entry["after_status"] == "captured"
    assert entry["after_text"] == "replaced content"


def test_sandboxed_rename_also_records_the_source_disappearing(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """Moving a file must record that its source path went away too.

    `_sandboxed_rename` only ever captured the destination side, so a move
    inside the workdir looked, to the audit trail and any ACP diff, like a new
    file appearing at the destination -- the source's disappearance was
    invisible. The source gets its own recorded fact: a change with no
    after-content (a removal is a change fact rather than a Diff), not
    a fabricated Diff.
    """
    src = tmp_path / "source3.txt"
    dst = tmp_path / "destination3.txt"
    src.write_text("moved again", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    os.rename(str(src), str(dst))

    resolved = agent_ctx.resolved_step_file_writes()
    by_path = {entry["path"]: entry for entry in resolved}
    assert str(src) in by_path, resolved

    source_entry = by_path[str(src)]
    assert source_entry["op_name"] == FILE_WRITE_OP_RENAME
    assert source_entry["before_status"] == "captured"
    assert source_entry["before_text"] == "moved again"
    assert source_entry["after_status"] == "absent"
    assert source_entry["after_text"] is None


def test_sandboxed_replace_also_records_the_source_disappearing(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    src = tmp_path / "source4.txt"
    dst = tmp_path / "destination4.txt"
    src.write_text("replaced source", encoding="utf-8")
    dst.write_text("old destination4", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    os.replace(str(src), str(dst))

    resolved = agent_ctx.resolved_step_file_writes()
    by_path = {entry["path"]: entry for entry in resolved}
    assert str(src) in by_path, resolved

    source_entry = by_path[str(src)]
    assert source_entry["op_name"] == FILE_WRITE_OP_OS_REPLACE
    assert source_entry["before_status"] == "captured"
    assert source_entry["before_text"] == "replaced source"
    assert source_entry["after_status"] == "absent"
    assert source_entry["after_text"] is None


def test_sandboxed_rmdir_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    directory = tmp_path / "empty_dir"
    directory.mkdir()

    agent_ctx.in_agent_exec = True
    os.rmdir(str(directory))

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_RMDIR
    assert entry["before_status"] == "not_a_regular_file"
    assert entry["after_status"] == "absent"


def test_sandboxed_rmtree_ledgers_a_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    directory = tmp_path / "whole_tree"
    directory.mkdir()
    (directory / "child.txt").write_text("nested", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    shutil.rmtree(str(directory))

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_RMTREE
    assert entry["before_status"] == "not_a_regular_file"
    assert entry["after_status"] == "absent"


def test_sandboxed_rmtree_of_a_nested_tree_still_ledgers_one_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """A subdirectory forces CPython's own fd-relative safe-descent (F-100).

    `shutil.rmtree`'s ``_rmtree_safe_fd`` opens each subdirectory with
    ``os.open(name, ..., dir_fd=<parent fd>)`` whenever the platform supports
    it (true here) -- a legitimate, trusted, dir_fd-relative caller that must
    keep working even though a direct dir_fd-relative call is refused below.
    """
    directory = tmp_path / "whole_tree"
    nested = directory / "nested"
    nested.mkdir(parents=True)
    (nested / "child.txt").write_text("deep", encoding="utf-8")

    agent_ctx.in_agent_exec = True
    shutil.rmtree(str(directory))

    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_RMTREE
    assert not directory.exists()


def test_a_direct_dir_fd_relative_os_open_is_refused(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """A dir_fd the Agent supplies directly is refused, not resolved wrongly.

    Without the refusal, `_sandboxed_os_open` would confine and ledger this
    call against ``tmp_path / "raw.txt"`` while the real ``os.open`` call
    resolves it relative to ``dir_fd`` instead -- a different path than the
    one actually opened (F-100/B-3).
    """
    directory = tmp_path / "some_dir"
    directory.mkdir()

    # Obtaining the directory fd is test setup, not the call under test.
    dir_fd = os.open(str(directory), os.O_RDONLY)
    try:
        agent_ctx.in_agent_exec = True
        with pytest.raises(PermissionError):
            os.open("raw.txt", os.O_WRONLY | os.O_CREAT, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)

    assert agent_ctx.resolved_step_file_writes() == []
    assert not (directory / "raw.txt").exists()


def test_a_direct_dir_fd_relative_unlink_is_refused(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    directory = tmp_path / "some_dir"
    directory.mkdir()
    target = directory / "to_delete.txt"
    target.write_text("still here", encoding="utf-8")

    # Obtaining the directory fd is test setup, not the call under test.
    dir_fd = os.open(str(directory), os.O_RDONLY)
    try:
        agent_ctx.in_agent_exec = True
        with pytest.raises(PermissionError):
            os.unlink("to_delete.txt", dir_fd=dir_fd)
    finally:
        os.close(dir_fd)

    assert agent_ctx.resolved_step_file_writes() == []
    assert target.exists()


def test_infra_writes_outside_agent_exec_are_never_ledgered(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """The ledger is an Agent-visible audit surface, not an infra write log."""
    agent_ctx.in_agent_exec = False
    path = tmp_path / "infra_written.txt"

    with builtins.open(path, "w") as handle:
        handle.write("infra content")

    assert agent_ctx.resolved_step_file_writes() == []


def test_rmtree_onexc_callback_write_is_still_ledgered(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """The suppression guard must not swallow an Agent write from `onexc`.

    `_write_capture_suppressed` exists only so `real_rmtree`'s own internal
    `os.unlink`/`os.rmdir` calls do not double-ledger the tree `_sandboxed_rmtree`
    already recorded as one top-level entry. Held for the whole `real_rmtree(...)`
    call instead of only that internal removal, it also swallows a write an
    Agent-supplied `onexc` callback performs when `rmtree` hits an error --
    that write lands on disk (the patched `open` still executes it) but never
    reaches the ledger, an unrelated write silently falling through the crack
    meant only for rmtree's own bookkeeping.
    """
    missing_target = tmp_path / "does_not_exist"
    side_effect_path = tmp_path / "onexc_side_effect.txt"

    def _onexc(
        _func: object, _path: str, _exc: BaseException
    ) -> None:  # pragma: no cover - exercised via shutil.rmtree
        with builtins.open(side_effect_path, "w") as handle:
            handle.write("leaked")

    agent_ctx.in_agent_exec = True
    shutil.rmtree(str(missing_target), onexc=_onexc)

    resolved = agent_ctx.resolved_step_file_writes()
    onexc_entries = [
        entry for entry in resolved if entry["path"] == str(side_effect_path)
    ]
    assert len(onexc_entries) == 1, resolved
    assert onexc_entries[0]["op_name"] == FILE_WRITE_OP_OPEN_WRITE
    assert onexc_entries[0]["after_status"] == "captured"
    assert onexc_entries[0]["after_text"] == "leaked"


class _PathHeldWhileResolved:
    """A path whose own code runs, and can wait, while the runtime resolves it."""

    def __init__(self, path: Path, while_resolved: Callable[[], object]) -> None:
        self._path = path
        self._while_resolved = while_resolved

    def __fspath__(self) -> str:
        self._while_resolved()
        return str(self._path)


class _ResolvingThread:
    """A thread that is inside `os.path.realpath` until it is told to leave."""

    def __init__(self, path: Path) -> None:
        self._inside = threading.Event()
        self._leave = threading.Event()
        held = _PathHeldWhileResolved(path, self._hold)
        self._thread = threading.Thread(target=os.path.realpath, args=(held,))
        self._thread.start()
        assert self._inside.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)

    def _hold(self) -> None:
        self._inside.set()
        self._leave.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)

    def leave(self) -> None:
        self._leave.set()
        self._thread.join(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert not self._thread.is_alive()


def _write_both_ways(directory: Path, descriptor: int, name: str) -> type | None:
    """Write `name` by path, then beside it by descriptor; the refusal that met."""

    with builtins.open(directory / name, "w") as handle:
        handle.write(name)
    flags = os.O_WRONLY | os.O_CREAT
    try:
        os.close(os.open(f"{name}.relative", flags, dir_fd=descriptor))
    except PermissionError as refusal:
        return type(refusal)
    return None


@pytest.fixture
def directory_descriptor(tmp_path: Path) -> Iterator[int]:
    descriptor = os.open(tmp_path, os.O_RDONLY)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("overlap", ["while_one_resolves", "after_two_crossed"])
def test_a_write_is_ledgered_and_confined_beside_threads_that_resolve_paths(
    tmp_path: Path,
    directory_descriptor: int,
    agent_ctx: SandboxProcessContext,
    overlap: str,
) -> None:
    """Only the thread that resolves a path is exempt, and only until it is done.

    Two resolutions that cross, the first to begin being the first to end, must
    not leave the exemption behind either.
    """

    agent_ctx.in_agent_exec = True
    first = _ResolvingThread(tmp_path)
    if overlap == "after_two_crossed":
        second = _ResolvingThread(tmp_path)
        first.leave()
        second.leave()
    try:
        refusal = _write_both_ways(tmp_path, directory_descriptor, "note.txt")
    finally:
        first.leave()

    assert refusal is PermissionError
    assert not (tmp_path / "note.txt.relative").exists()
    entry = _one_write(agent_ctx)
    assert entry["path"] == str(tmp_path / "note.txt")
    assert entry["after_text"] == "note.txt"


def test_what_agent_code_starts_while_a_path_resolves_is_ledgered_and_confined(
    tmp_path: Path, directory_descriptor: int, agent_ctx: SandboxProcessContext
) -> None:
    """A task or thread begun inside a resolution does not keep its exemption."""

    refusals: dict[str, type | None] = {}
    tasks: list[asyncio.Task[None]] = []

    def write(name: str) -> None:
        refusals[name] = _write_both_ways(tmp_path, directory_descriptor, name)

    async def write_later(name: str) -> None:
        await asyncio.sleep(0)
        write(name)
        await asyncio.to_thread(write, f"{name}.worker")

    def start() -> None:
        tasks.append(asyncio.create_task(write_later("task")))
        thread = threading.Thread(target=write, args=("thread",))
        thread.start()
        thread.join(RUNTIME_OBSERVATION_BUDGET_SECONDS)

    async def resolve() -> None:
        os.path.realpath(_PathHeldWhileResolved(tmp_path, start))
        await asyncio.gather(*tasks)

    agent_ctx.in_agent_exec = True
    asyncio.run(resolve())

    assert refusals == dict.fromkeys(("thread", "task", "task.worker"), PermissionError)
    written = {entry["path"] for entry in agent_ctx.resolved_step_file_writes()}
    assert written == {str(tmp_path / name) for name in refusals}


@pytest.mark.parametrize(
    "act",
    [
        lambda fd: os.open("inside/note.txt", os.O_RDONLY, dir_fd=fd),
        lambda fd: os.stat("inside/note.txt", dir_fd=fd),
        lambda fd: os.lstat("inside/note.txt", dir_fd=fd),
        lambda fd: os.readlink("inside/link", dir_fd=fd),
        lambda fd: os.symlink("note.txt", "inside/new", dir_fd=fd),
        lambda fd: os.mkdir("inside/new", dir_fd=fd),
        lambda fd: os.chmod("inside/note.txt", 0o600, dir_fd=fd),
        lambda fd: os.utime("inside/note.txt", (0, 0), dir_fd=fd),
        lambda fd: os.unlink("inside/note.txt", dir_fd=fd),
        lambda fd: os.rmdir("inside/empty", dir_fd=fd),
        lambda fd: os.rename("inside/note.txt", "new", src_dir_fd=fd),
        lambda fd: os.replace("new", "inside/note.txt", dst_dir_fd=fd),
        lambda fd: shutil.rmtree("inside", dir_fd=fd),
        lambda fd: os.chmod(fd, 0o700),
        lambda fd: os.fchmod(fd, 0o700),
        lambda fd: os.utime(fd, (0, 0)),
    ],
    ids=[
        "open",
        "stat",
        "lstat",
        "readlink",
        "symlink",
        "mkdir",
        "chmod",
        "utime",
        "unlink",
        "rmdir",
        "rename",
        "replace",
        "rmtree",
        "chmod_itself",
        "fchmod_itself",
        "utime_itself",
    ],
)
def test_a_directory_descriptor_reaches_nothing_its_path_would_not(
    tmp_path: Path, agent_ctx: SandboxProcessContext, act: Callable[[int], object]
) -> None:
    """Every check judges a path; a path beside a descriptor is another one."""

    inside = tmp_path / "inside"
    inside.mkdir()
    (inside / "empty").mkdir()
    (inside / "note.txt").write_text("kept", encoding="utf-8")
    (inside / "link").symlink_to("note.txt")

    def state() -> list[tuple[str, int, int]]:
        return sorted(
            (str(path), path.lstat().st_mode, path.lstat().st_mtime_ns)
            for path in (tmp_path, *tmp_path.rglob("*"))
        )

    before = state()
    agent_ctx.in_agent_exec = True
    descriptor = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(PermissionError):
            act(descriptor)
    finally:
        agent_ctx.in_agent_exec = False
        os.close(descriptor)

    assert state() == before


def test_unlink_of_an_ungrounded_existing_file_succeeds(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "ungrounded_unlink.txt"
    path.write_text("will be gone", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(())
    agent_ctx.in_agent_exec = True

    os.unlink(str(path))

    assert not path.exists()
    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_UNLINK
    assert entry["before_status"] == "captured"
    assert entry["before_text"] == "will be gone"
    assert entry["after_status"] == "absent"


def test_rmtree_over_an_ungrounded_file_removes_the_tree(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    directory = tmp_path / "ungrounded_tree"
    directory.mkdir()
    ungrounded = directory / "ungrounded.txt"
    ungrounded.write_text("must survive", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(())
    agent_ctx.in_agent_exec = True

    shutil.rmtree(str(directory))

    assert not directory.exists()
    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_RMTREE
    assert entry["before_status"] == "not_a_regular_file"
    assert entry["after_status"] == "absent"


def test_rmtree_over_a_fully_grounded_tree_still_removes_it_and_ledgers_once(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    directory = tmp_path / "grounded_tree"
    directory.mkdir()
    grounded = directory / "grounded.txt"
    grounded.write_text("grounded", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(
        (
            GroundedWriteGrant(
                path=str(grounded.resolve()), sha256=sha256_hex("grounded")
            ),
        )
    )
    agent_ctx.in_agent_exec = True

    shutil.rmtree(str(directory))

    assert not directory.exists()
    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_RMTREE
    assert entry["before_status"] == "not_a_regular_file"
    assert entry["after_status"] == "absent"


def test_reopening_the_same_path_within_one_step_resolves_the_earlier_write(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """A path written twice in one Step must not get a fabricated after-content.

    Truncate-then-rewrite (open/close, then open/close again on the same
    path) must record the *first* write's own after-content -- what the file
    actually held right after that write closed -- not the second write's
    content applied to both ledger entries. Grouping unresolved entries by
    path and reading each unique path once at Step end (the old behaviour)
    makes entry 1 lie: it would claim the file was created already containing
    "second-longer", which it never held.
    """
    path = tmp_path / "a.txt"
    agent_ctx.in_agent_exec = True

    with builtins.open(path, "w") as handle:
        handle.write("first")
    with builtins.open(path, "w") as handle:
        handle.write("second-longer")

    resolved = agent_ctx.resolved_step_file_writes()
    assert len(resolved) == 2, resolved
    first_entry, second_entry = resolved

    assert first_entry["before_status"] == "absent"
    assert first_entry["after_status"] == "captured"
    assert first_entry["after_text"] == "first"

    assert second_entry["before_status"] == "captured"
    assert second_entry["before_text"] == "first"
    assert second_entry["after_status"] == "captured"
    assert second_entry["after_text"] == "second-longer"


@pytest.mark.parametrize("operation", sorted(CAPTURED_FILE_WRITE_OPS))
def test_captured_write_operations_have_an_audit_direction(operation: str) -> None:
    assert file_operation_direction(operation) is FileOperationDirection.WRITE


# -- STATED-GUARANTEE-002: os.truncate is patched and grounded like its
# -- sibling mutation entrypoints; os.ftruncate needs no confinement check of
# -- its own because a writable descriptor can only come from an already-
# -- patched, already-grounded open.


def test_os_truncate_outside_the_workdir_is_denied(
    agent_ctx: SandboxProcessContext,
) -> None:
    """Reproduces the defect before this clause: `os.truncate` was absent
    from the installed patch set, so `os.truncate("/outside/the/workdir", 0)`
    reached the real filesystem with no confinement check at all. The
    confinement raises before any real truncate, so no file is touched here
    -- same synthetic outside-path pattern as
    test_managed_process_installs_confinement.
    """
    outside = "/perdura_confinement_denied_probe/f.txt"
    agent_ctx.in_agent_exec = True

    with pytest.raises(PermissionError, match="Path escapes workdir"):
        os.truncate(outside, 0)


def test_os_truncate_on_an_ungrounded_existing_file_is_denied(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "ungrounded_truncate.txt"
    path.write_text("must not shrink", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(())
    agent_ctx.in_agent_exec = True

    with pytest.raises(PermissionError):
        os.truncate(str(path), 0)

    assert path.read_text(encoding="utf-8") == "must not shrink"
    assert agent_ctx.resolved_step_file_writes() == []


def test_os_truncate_ledgers_a_write_when_grounded(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    path = tmp_path / "grounded_truncate.txt"
    path.write_text("truncate me", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(
        (
            GroundedWriteGrant(
                path=str(path.resolve()), sha256=sha256_hex("truncate me")
            ),
        )
    )
    agent_ctx.in_agent_exec = True

    os.truncate(str(path), 5)

    assert path.read_text(encoding="utf-8") == "trunc"
    entry = _one_write(agent_ctx)
    assert entry["op_name"] == FILE_WRITE_OP_OS_TRUNCATE
    assert entry["before_status"] == "captured"
    assert entry["before_text"] == "truncate me"
    assert entry["after_status"] == "captured"
    assert entry["after_text"] == "trunc"


def test_os_ftruncate_on_a_descriptor_from_a_grounded_open_succeeds(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """`os.ftruncate` is deliberately not patched: a writable descriptor can
    only come from `builtins.open`/`os.open`, both already confined and
    grounded at open time, so the descriptor form inherits those checks
    rather than needing its own.
    """
    path = tmp_path / "fd_truncate.txt"
    path.write_text("descriptor form", encoding="utf-8")
    agent_ctx.configure_grounded_write_grants(
        (
            GroundedWriteGrant(
                path=str(path.resolve()), sha256=sha256_hex("descriptor form")
            ),
        )
    )
    agent_ctx.in_agent_exec = True

    with builtins.open(path, "r+") as handle:
        handle.truncate(4)

    assert path.read_text(encoding="utf-8") == "desc"


@pytest.mark.parametrize("original", [b"line\r\n", b"\xff\xfe\x00"])
def test_a_python_read_grounds_a_same_step_overwrite(
    tmp_path: Path, agent_ctx: SandboxProcessContext, original: bytes
) -> None:
    path = tmp_path / "observed.bin"
    path.write_bytes(original)
    agent_ctx.configure_grounded_write_grants(())
    agent_ctx.in_agent_exec = True
    assert path.read_bytes() == original
    path.write_bytes(b"changed")
    assert path.read_bytes() == b"changed"


def test_a_replaced_canonical_path_does_not_transfer_a_prior_observation(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    observed = tmp_path / "observed.txt"
    unobserved = tmp_path / "unobserved.txt"
    observed.write_bytes(b"identical bytes")
    unobserved.write_bytes(b"identical bytes")
    grant = GroundedWriteGrant(
        path=str(observed.resolve()), sha256=sha256_hex("identical bytes")
    )
    observed.unlink()
    observed.symlink_to(unobserved)
    agent_ctx.configure_grounded_write_grants((grant,))
    agent_ctx.in_agent_exec = True
    with pytest.raises(PermissionError):
        observed.write_bytes(b"must not overwrite")
    assert unobserved.read_bytes() == b"identical bytes"
