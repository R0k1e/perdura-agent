"""A running Host installs a Plugin's dependencies and asks to start again.

The installer is an executable `uv` on PATH that works offline: it fails or
hangs while a marker file exists, and otherwise writes the distribution where it
is told.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.manifest import PluginManifest
from perdura.contracts.dashboard.plugins import (
    DashboardPluginDependencyView,
    PluginDependencyState,
)
from perdura.infra.plugin.dependency_installation import (
    HostPluginDependencyInstallation,
)
from perdura.infra.process.managed_process import ProcessOutput, ProcessRegistry

_PACKAGE = "perdura-absent-sdk"
_MODULE = "perdura_absent_sdk"
_UV = f"""#!{sys.executable}
import sys
import time
from pathlib import Path
offline = Path(__file__).with_name("offline")
if offline.exists():
    sys.exit("error: the package index cannot be reached")
if Path(__file__).with_name("silent").exists():
    time.sleep(3600)
root = Path(sys.argv[sys.argv.index("--target") + 1])
(root / "{_MODULE}.py").write_text("")
info = root / "{_MODULE}-1.0.dist-info"
info.mkdir()
(info / "METADATA").write_text("Metadata-Version: 2.1\\nName: {_PACKAGE}\\nVersion: 1.0\\n")
"""


def _manifest(name: str) -> PluginManifest:
    return PluginManifest.model_validate_json(
        f"""{{
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "{name}", "version": "1.0.0", "description": "Needs an SDK.",
            "extensions": {{"dev.perdura": {{"python_dependencies": [
                {{"package": "{_PACKAGE}", "version": ">=1.0", "optional": true}}
            ]}}}}
        }}"""
    )


@pytest.fixture
def index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the offline installer on PATH; its `offline` sibling makes it fail."""

    tools = tmp_path / "tools"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text(_UV)
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(sys, "path", list(sys.path))
    return tools


def _installation(
    tmp_path: Path, registry: ProcessRegistry, restart: Callable[[str], None]
) -> HostPluginDependencyInstallation:
    return HostPluginDependencyInstallation(
        instance_dir=tmp_path / "instance",
        process_registry=registry,
        absent_modules={},
        unusable=lambda _: None,
        restart_host=restart,
    )


async def _settled(
    installation: HostPluginDependencyInstallation, manifest: PluginManifest
) -> DashboardPluginDependencyView:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            view = installation.view(manifest)
            if view.state is not PluginDependencyState.INSTALLING:
                return view
            await anyio.sleep(0.01)


async def test_a_failed_installation_names_its_cause_and_a_retry_installs(
    tmp_path: Path, index: Path, process_registry: ProcessRegistry
) -> None:
    (index / "offline").touch()
    restarts: list[str] = []
    installation = _installation(tmp_path, process_registry, restarts.append)
    plugin = _manifest("needs-sdk")
    assert installation.view(plugin).state is PluginDependencyState.MISSING

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(installation.run)
        installation.start(plugin)
        failed = await _settled(installation, plugin)
        assert failed.state is PluginDependencyState.FAILED
        assert "the package index cannot be reached" in (failed.failure or "")
        assert restarts == []

        (index / "offline").unlink()
        installation.start(plugin)
        installed = await _settled(installation, plugin)
        assert installed.state is PluginDependencyState.RESTARTING
        assert len(restarts) == 1
        tasks.cancel_scope.cancel()

    started_again = _installation(tmp_path, process_registry, restarts.append)
    assert started_again.view(plugin).state is PluginDependencyState.READY


async def test_an_installer_that_hangs_is_stopped_and_the_reason_says_what_to_do(
    tmp_path: Path,
    index: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (index / "silent").touch()
    limits: list[float | None] = []
    run = process_registry.run

    async def run_briefly(
        command: tuple[str, ...], *, env: dict[str, str] | None, timeout: float | None
    ) -> ProcessOutput:
        limits.append(timeout)
        return await run(command, env=env, timeout=0.5)

    monkeypatch.setattr(process_registry, "run", run_briefly)
    installation = _installation(tmp_path, process_registry, lambda _: None)
    plugin = _manifest("needs-sdk")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(installation.run)
        installation.start(plugin)
        failed = await _settled(installation, plugin)
        tasks.cancel_scope.cancel()

    assert limits == [1800.0]
    assert failed.state is PluginDependencyState.FAILED
    assert failed.failure == (
        f"installing {_PACKAGE}>=1.0 did not finish within 30 minutes and was "
        "stopped. Check the network connection, then install again."
    )


async def test_a_second_plugin_waits_for_the_installation_underway(
    tmp_path: Path, index: Path, process_registry: ProcessRegistry
) -> None:
    installation = _installation(tmp_path, process_registry, lambda _: None)
    installation.start(_manifest("first"))
    with pytest.raises(ValueError, match="first"):
        installation.start(_manifest("second"))
    joined = installation.start(_manifest("first"))
    assert joined.state is PluginDependencyState.INSTALLING
