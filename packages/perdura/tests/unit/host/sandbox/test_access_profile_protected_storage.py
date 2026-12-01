"""Protected storage is read-only to a Task exactly when a writable mount holds it.

Declaring it read-only also makes it readable at every boundary, so a profile
declares it only under a read-write mount that already exposes it; any other
profile gains nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.execution.sandbox import ProcessMode, SandboxProfile
from perdura.abi.execution.workdir import FileAccess
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts


def _profile(
    tmp_path: Path,
    mount: tuple[Path, FileAccess] | None,
) -> SandboxProfile:
    workdir = tmp_path / "home" / ".perdura" / "job" / "task" / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    return base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=SandboxAccessSeed(
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            process_mode=ProcessMode.ALLOW,
        ),
        workdir=workdir,
        runtime_root=tmp_path / "home" / ".perdura" / "job" / "tasks" / "task",
        storage_dir=workdir,
        capability_roots=() if mount is None else (mount,),
        protected_storage_roots=(
            tmp_path / "home" / ".perdura",
            tmp_path / "cache",
        ),
    )


@pytest.mark.parametrize(
    "mount",
    [
        None,
        ("home", FileAccess.READ_ONLY),
        ("elsewhere", FileAccess.READ_WRITE),
    ],
)
def test_no_writable_mount_holding_protected_storage_adds_no_read_only_path(
    tmp_path: Path,
    mount: tuple[str, FileAccess] | None,
) -> None:
    baseline = _profile(tmp_path, None)
    resolved = None if mount is None else ((tmp_path / mount[0]).resolve(), mount[1])

    assert _profile(tmp_path, resolved).runtime_ro_paths == baseline.runtime_ro_paths


def test_a_writable_mount_holding_protected_storage_makes_it_read_only(
    tmp_path: Path,
) -> None:
    baseline = _profile(tmp_path, None)
    profile = _profile(tmp_path, ((tmp_path / "home"), FileAccess.READ_WRITE))

    assert set(profile.runtime_ro_paths) - set(baseline.runtime_ro_paths) == {
        str((tmp_path / "home" / ".perdura").resolve())
    }
