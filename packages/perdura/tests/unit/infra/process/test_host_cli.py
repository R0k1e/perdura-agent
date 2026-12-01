"""The Host CLI authority resolves from the immutable startup snapshot."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
    capture_host_execution_snapshot,
)
from perdura.infra.process.host_cli import HostCliExecutableUnavailable, HostCliExecutor
from perdura.infra.process.managed_process import ProcessRegistry


@pytest.mark.asyncio
async def test_resolution_uses_startup_host_path_not_live_process_environment(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "host-cli"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    snapshot = capture_host_execution_snapshot(
        {
            "PATH": str(tmp_path),
            "HOME": str(tmp_path / "home"),
            "PERDURA_INSTANCE_DIR": "/host-only-instance",
        }
    )
    executor = HostCliExecutor(
        host_environment=snapshot,
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL,
        ),
        process_registry=process_registry,
    )
    monkeypatch.setenv("PATH", os.defpath)

    assert executor.resolve("host-cli") == str(executable)
    assert executor.environment()["PATH"] == str(tmp_path)


@pytest.mark.asyncio
async def test_external_spawn_refuses_an_unproven_root_host_identity(
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = capture_host_execution_snapshot({"PATH": os.defpath, "HOME": "/tmp"})
    executor = HostCliExecutor(
        host_environment=snapshot,
        host_execution=HostExecutionPolicy(),
        process_registry=process_registry,
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    with pytest.raises(HostCliExecutableUnavailable):
        await executor.spawn(("sh", "-c", "true"))
