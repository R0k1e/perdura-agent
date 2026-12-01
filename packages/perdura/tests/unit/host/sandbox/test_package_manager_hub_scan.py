"""Each profile reads a package manager's formula hub once per prefix."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers.work_counters import count_path_calls
from perdura.abi.execution.process_environment import capture_host_execution_snapshot
from perdura.infra.runtime.sandbox import access_profile
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts


def _prefix(tmp_path: Path) -> tuple[Path, Path]:
    prefix = tmp_path / "homebrew"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "sbin").mkdir()
    (prefix / "opt").mkdir()
    (prefix / "Cellar" / "readline" / "8.2").mkdir(parents=True)
    (prefix / "opt" / "readline").symlink_to(prefix / "Cellar" / "readline" / "8.2")
    return prefix, prefix / "opt"


def test_a_profile_lists_a_shared_prefix_hub_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(access_profile.sys, "platform", "darwin")
    prefix, opt = _prefix(tmp_path.resolve())
    host = capture_host_execution_snapshot(
        {"PATH": os.pathsep.join(str(prefix / name) for name in ("bin", "sbin"))}
    )
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    listings = count_path_calls(monkeypatch, "iterdir")

    profile = base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=SandboxAccessSeed(file_read_roots=(str(workdir),)),
        workdir=workdir,
        runtime_root=workdir / "runtime",
        storage_dir=workdir,
        host_environment=host,
    )

    assert listings.total() == 1
    assert str(prefix / "Cellar" / "readline" / "8.2") in profile.file_read_roots
    assert str(opt) in profile.file_read_roots
    assert str(prefix / "bin") in profile.file_read_roots
    assert str(prefix / "sbin") in profile.file_read_roots
