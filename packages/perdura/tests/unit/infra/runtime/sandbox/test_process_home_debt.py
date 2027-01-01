"""A bounded shutdown that could not release a process home states it, and the
next start of the same instance reclaims exactly what was named.

A shutdown releases what it holds or states what it kept. These exercise the durable
record (`ShutdownDebtRecord` / `ShutdownDebtPublication` /
`reclaim_shutdown_debt`) and the registry's own bounded-close bookkeeping
(`ProcessHomeRegistry.aclose` / `unreleased_namespaces`) independently of the
Linux-only mount-namespace machinery those pieces sit beside: constructing a
`SandboxProcessHome` and destroying its scratch directories needs no
namespace, and `TaskProcessHomeNamespace` accepts any file descriptor, so the
platform-gated `acquire()` path is not needed to prove this contract.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import anyio
import pytest
from helpers.controlled_child_process import (
    controlled_child_process,
    earlier_process,
)
from perdura.abi.execution.sandbox import (
    SandboxProcessHome,
    credential_mask_layer,
)
from perdura.infra.process import process_liveness
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HeldDirectoryAnchor
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeRegistry,
    ProcessHomeUnavailable,
    TaskProcessHomeNamespace,
    UnreleasedProcessHome,
)
from perdura.infra.runtime.shutdown_debt import (
    ShutdownDebtPublication,
    ShutdownDebtRecord,
    reclaim_shutdown_debt,
    shutdown_debt_path,
)


async def _publish_debt(instance_root: Path, record: ShutdownDebtRecord) -> None:
    assert ShutdownDebtPublication(instance_root).publish(record)


def _process_home(root: Path, name: str) -> SandboxProcessHome:
    host_home = root / name / "host-home"
    host_home.mkdir(parents=True)
    return SandboxProcessHome(
        host_home=str(host_home),
        lower=str(host_home),
        upper=str(root / name / "upper"),
        work=str(root / name / "work"),
        merged=str(root / name / "merged"),
    )


def _write_scratch(process_home: SandboxProcessHome) -> None:
    """Populate exactly what `_discard_overlay_scratch` is responsible for."""
    work = Path(process_home.work)
    work.mkdir(parents=True)
    (work / "leftover.tmp").write_text("scratch", encoding="utf-8")
    Path(process_home.merged).mkdir(parents=True)
    Path(process_home.upper).mkdir(parents=True)
    (Path(process_home.upper) / "kept.txt").write_text("private", encoding="utf-8")


async def test_write_with_no_entries_touches_nothing(tmp_path: Path) -> None:
    """A clean shutdown must not perform new filesystem work.

    The debt sidecar's parent directory is never created when there is
    nothing to state -- there is no stale record to clear, because a previous
    debt would already have been consumed by this instance's own start.
    """
    await _publish_debt(tmp_path, ShutdownDebtRecord())

    assert not shutdown_debt_path(tmp_path).exists()
    assert not (tmp_path / "_instance").exists()


async def test_write_then_reclaim_round_trips_the_named_identity(
    tmp_path: Path,
) -> None:
    process_home = _process_home(tmp_path, "task-a")
    _write_scratch(process_home)
    entries = (
        UnreleasedProcessHome(runtime_identity="task-a", process_home=process_home),
    )

    await _publish_debt(tmp_path, ShutdownDebtRecord(entries=entries))
    debt_path = shutdown_debt_path(tmp_path)
    assert debt_path.is_file()
    persisted = ShutdownDebtRecord.model_validate_json(
        debt_path.read_text(encoding="utf-8")
    )
    assert persisted.entries == entries


async def test_reclaim_discards_scratch_keeps_upper_and_clears_the_record(
    tmp_path: Path,
) -> None:
    process_home = _process_home(tmp_path, "task-a")
    _write_scratch(process_home)
    await _publish_debt(
        tmp_path,
        ShutdownDebtRecord(
            entries=(
                UnreleasedProcessHome(
                    runtime_identity="task-a", process_home=process_home
                ),
            )
        ),
    )

    reclaimed = await reclaim_shutdown_debt(tmp_path)

    assert reclaimed.entries == (
        UnreleasedProcessHome(runtime_identity="task-a", process_home=process_home),
    )
    # Scratch is gone.
    assert not Path(process_home.work).exists()
    assert not Path(process_home.merged).exists()
    # The Task-private upper is not scratch and is kept.
    assert (Path(process_home.upper) / "kept.txt").is_file()
    # The debt is consumed: a second start finds nothing.
    assert not shutdown_debt_path(tmp_path).exists()


async def test_reclaim_changes_nothing_a_masked_link_leads_to(tmp_path: Path) -> None:
    """The masks keep a linked folder of the Host home as the link it is."""

    process_home = _process_home(tmp_path, "task-a")
    _write_scratch(process_home)
    dotfiles = Path(process_home.host_home) / "dotfiles"
    dotfiles.mkdir()
    dotfiles.chmod(0o755)
    masks = Path(credential_mask_layer(process_home))
    masks.mkdir(parents=True)
    (masks / ".docker").symlink_to(dotfiles)
    await _publish_debt(
        tmp_path,
        ShutdownDebtRecord(
            entries=(
                UnreleasedProcessHome(
                    runtime_identity="task-a", process_home=process_home
                ),
            )
        ),
    )

    await reclaim_shutdown_debt(tmp_path)

    assert not masks.exists()
    assert stat.S_IMODE(dotfiles.stat().st_mode) == 0o755


async def test_reclaim_on_a_clean_instance_is_silent(tmp_path: Path) -> None:
    """The overwhelming majority of starts: no sidecar, nothing to do."""
    reclaimed = await reclaim_shutdown_debt(tmp_path)

    assert reclaimed.entries == ()


async def test_reclaim_is_idempotent(tmp_path: Path) -> None:
    process_home = _process_home(tmp_path, "task-a")
    _write_scratch(process_home)
    await _publish_debt(
        tmp_path,
        ShutdownDebtRecord(
            entries=(
                UnreleasedProcessHome(
                    runtime_identity="task-a", process_home=process_home
                ),
            )
        ),
    )

    first = await reclaim_shutdown_debt(tmp_path)
    second = await reclaim_shutdown_debt(tmp_path)

    assert len(first.entries) == 1
    assert second.is_clean


async def test_failed_reclaim_preserves_the_durable_resource_statement(
    tmp_path: Path,
) -> None:
    home = _process_home(tmp_path, "stuck")
    _write_scratch(home)
    (Path(home.merged) / "still-mounted").write_text("owned", encoding="utf-8")
    record = ShutdownDebtRecord(
        entries=(UnreleasedProcessHome(runtime_identity="stuck", process_home=home),)
    )
    await _publish_debt(tmp_path, record)

    with pytest.raises(OSError):
        await reclaim_shutdown_debt(tmp_path)

    assert (
        ShutdownDebtRecord.model_validate_json(
            shutdown_debt_path(tmp_path).read_text(encoding="utf-8")
        )
        == record
    )


async def test_a_statement_that_names_shared_sockets_still_reconciles(
    tmp_path: Path,
) -> None:
    """A Host that stopped before each sandbox had its own channel wrote these."""

    path = shutdown_debt_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "processes": [],
                "hub_sockets": [{"path": "/gone.sock", "device": 1, "inode": 1}],
                "entries": [],
            }
        ),
        encoding="utf-8",
    )

    assert (await reclaim_shutdown_debt(tmp_path)).is_clean
    assert not path.exists()


async def test_reclaim_does_not_signal_a_recycled_process_identity(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    process = await ManagedProcess.spawn(
        (sys.executable, "-c", "import sys; sys.stdin.buffer.read()"),
        kind=ManagedProcessKind.SETUP,
        stdin=-1,
        registry=process_registry,
    )
    try:
        identity = capture_process_identity(process.pid)
        assert identity is not None
        previous = earlier_process(identity)
        await _publish_debt(tmp_path, ShutdownDebtRecord(processes=(previous,)))

        await reclaim_shutdown_debt(tmp_path)

        assert process.is_alive
    finally:
        await process.hard_kill()


async def test_reclaim_keeps_what_an_undecided_live_process_may_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older Linux record after a clock step may name the live process.

    It may as well name a stranger, so the process is not signalled, its home
    stays, and the record waits for a start that can decide.
    """

    home = _process_home(tmp_path, "task-a")
    _write_scratch(home)
    async with controlled_child_process() as child:
        pid = child.identity.pid
        recorded = ProcessIdentity(pid=pid, create_time=1_766_634_123.77)
        stepped = ProcessIdentity(
            pid=pid,
            create_time=recorded.create_time - 5.0,
            boot_id="3f1c6f0e-8a41-4a7e-9f0b-5a1f7f8f2d10",
            start_ticks=8_412_377,
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                process_liveness, "observe_process_identity", lambda _pid: stepped
            )
            record = ShutdownDebtRecord(
                processes=(recorded,),
                entries=(
                    UnreleasedProcessHome(runtime_identity="task-a", process_home=home),
                ),
            )
            await _publish_debt(tmp_path, record)

            assert await reclaim_shutdown_debt(tmp_path) == record

            assert child.process.returncode is None
            assert (Path(home.work) / "leftover.tmp").is_file()
            assert shutdown_debt_path(tmp_path).is_file()
        await child.release()

    await reclaim_shutdown_debt(tmp_path)

    assert not Path(home.work).exists()
    assert not shutdown_debt_path(tmp_path).exists()


def _fake_namespace(
    process_home: SandboxProcessHome, runtime_identity: str
) -> TaskProcessHomeNamespace:
    """Use the actual scratch directory while replacing Linux namespace handles."""
    descriptor = os.open(process_home.merged, os.O_RDONLY | os.O_DIRECTORY)
    try:
        anchor = HeldDirectoryAnchor(descriptor)
    finally:
        os.close(descriptor)
    return TaskProcessHomeNamespace(
        runtime_identity=runtime_identity,
        process_home=process_home,
        user_namespace_fd=-1,
        mount_namespace_fd=-1,
        merged_anchor=anchor,
    )


async def test_aclose_confirms_and_forgets_every_namespace(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    registry = ProcessHomeRegistry(
        process_registry, namespace_factory=_create_fake_namespace
    )
    for name in ("task-a", "task-b"):
        process_home = _process_home(tmp_path, name)
        _write_scratch(process_home)
        await registry.acquire(runtime_identity=name, process_home=process_home)

    await registry.aclose()

    assert registry.unreleased_namespaces() == ()


async def test_a_stop_with_no_time_left_still_begins_every_release(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    """A spent stop budget bounds only the wait: the releases still begin."""
    registry = ProcessHomeRegistry(
        process_registry, namespace_factory=_create_fake_namespace
    )
    process_home = _process_home(tmp_path, "task-a")
    _write_scratch(process_home)
    await registry.acquire(runtime_identity="task-a", process_home=process_home)

    with anyio.move_on_after(0):
        await registry.aclose()

    with pytest.raises(ProcessHomeUnavailable):
        await registry.acquire(
            runtime_identity="task-b", process_home=_process_home(tmp_path, "task-b")
        )
    await registry.aclose()
    assert registry.unreleased_namespaces() == ()
    assert not (Path(process_home.work) / "leftover.tmp").exists()


async def test_a_stop_with_no_time_left_closes_an_empty_registry(
    process_registry: ProcessRegistry,
) -> None:
    registry = ProcessHomeRegistry(
        process_registry, namespace_factory=_create_fake_namespace
    )

    with anyio.move_on_after(0) as scope:
        await registry.aclose()

    assert not scope.cancelled_caught


async def test_a_bounded_aclose_names_only_what_it_did_not_confirm(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    """Cutting `aclose()` off partway must leave exactly the unfinished entry.

    One namespace's close hangs forever; the other's completes immediately.
    Bounding the whole call with an external deadline must report the stuck
    one by identity and must not also lose track of -- or wrongly re-report --
    the one that already finished.
    """
    registry = ProcessHomeRegistry(
        process_registry, namespace_factory=_create_fake_namespace
    )
    fast_home = _process_home(tmp_path, "task-fast")
    stuck_home = _process_home(tmp_path, "task-stuck")
    for name, process_home in (("task-fast", fast_home), ("task-stuck", stuck_home)):
        _write_scratch(process_home)
        await registry.acquire(runtime_identity=name, process_home=process_home)

    hang_forever = anyio.Event()
    real_aclose = TaskProcessHomeNamespace.aclose

    async def _patched_aclose(self: TaskProcessHomeNamespace) -> None:
        if self.runtime_identity == "task-stuck":
            await hang_forever.wait()
        else:
            await real_aclose(self)

    original = TaskProcessHomeNamespace.aclose
    TaskProcessHomeNamespace.aclose = _patched_aclose  # type: ignore[method-assign]
    try:
        with anyio.move_on_after(0.05) as scope:
            await registry.aclose()
        assert scope.cancel_called
    finally:
        TaskProcessHomeNamespace.aclose = original  # type: ignore[method-assign]
        hang_forever.set()

    unreleased = registry.unreleased_namespaces()
    try:
        assert unreleased == (
            UnreleasedProcessHome(
                runtime_identity="task-stuck", process_home=stuck_home
            ),
        )
    finally:
        await registry.aclose()


pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _create_fake_namespace(
    *,
    runtime_identity: str,
    process_home: SandboxProcessHome,
    credential_files: tuple[Path, ...],
) -> TaskProcessHomeNamespace:
    del credential_files
    return _fake_namespace(process_home, runtime_identity)
