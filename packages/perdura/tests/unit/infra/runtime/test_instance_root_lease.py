"""An Instance root lease fails once its path names another directory or none."""

from __future__ import annotations

import select
import shutil
from pathlib import Path

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.work_counters import count_path_calls
from perdura.app.runtime_availability import InstanceRootUnavailableError
from perdura.infra.runtime.instance_root_lease import InstanceRootLease


@pytest.fixture(
    params=[pytest.param(False, id="asyncio"), pytest.param(True, id="uvloop")]
)
def anyio_backend(request: pytest.FixtureRequest) -> tuple[str, dict[str, bool]]:
    return ("asyncio", {"use_uvloop": request.param})


_KERNEL_VNODES = hasattr(select, "kqueue")


async def _lost(lease: InstanceRootLease) -> None:
    """The loss is reported by itself where the kernel reports vnode changes."""

    if not _KERNEL_VNODES:
        assert not lease.available()
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await lease.invalidated.wait()
    assert not lease.available()
    with pytest.raises(InstanceRootUnavailableError):
        lease.require()


@pytest.mark.anyio
@pytest.mark.skipif(not _KERNEL_VNODES, reason="reads check the path without kqueue")
async def test_an_untouched_root_stays_available_without_reading_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    counted = count_path_calls(monkeypatch, "stat")
    with InstanceRootLease(root) as lease:
        assert lease.available()
        counted.reset()
        for _ in range(100):
            lease.require()
        (root / "written-inside.txt").write_text("state\n")
        await anyio.wait_all_tasks_blocked()
        for _ in range(100):
            lease.require()
        assert lease.available()
        assert counted.total() == 0
        assert not lease.invalidated.is_set()


@pytest.mark.anyio
async def test_a_renamed_root_fails_every_later_read(tmp_path: Path) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    with InstanceRootLease(root) as lease:
        root.rename(tmp_path / "moved")
        await _lost(lease)


@pytest.mark.anyio
async def test_a_root_replaced_by_another_directory_fails_every_later_read(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    with InstanceRootLease(root) as lease:
        root.rename(tmp_path / "moved")
        root.mkdir()
        await _lost(lease)


@pytest.mark.anyio
async def test_a_renamed_ancestor_fails_every_later_read(tmp_path: Path) -> None:
    ancestor = tmp_path / "home"
    root = ancestor / "nested" / "instance"
    root.mkdir(parents=True)
    with InstanceRootLease(root) as lease:
        ancestor.rename(tmp_path / "elsewhere")
        await _lost(lease)


@pytest.mark.anyio
async def test_a_deleted_root_fails_every_later_read(tmp_path: Path) -> None:
    root = tmp_path / "instance"
    (root / "inside").mkdir(parents=True)
    with InstanceRootLease(root) as lease:
        shutil.rmtree(root)
        await _lost(lease)
