"""The running Host's one owner of Plugin dependency installations.

A person starts an installation from the Dashboard. It runs beside the Host's
work through the same installer as `perdura plugin-deps install`, and the Host
starts again once it succeeds: tool modules and Plugin registrations are
resolved at startup, so only a new Host declares what became available. State
lives in memory; after the restart the installed packages are the state.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path

from anyio import create_memory_object_stream, from_thread, to_thread
from loguru import logger
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.tool.documentation_snapshot import AbsentModule
from perdura.contracts.dashboard.plugins import (
    DashboardPluginDependencyView,
    PluginDependencyInstallStage,
    PluginDependencyState,
)
from perdura.infra.plugin.python_dependencies import (
    PluginDependencyInstallError,
    install_command_for,
    install_plugin_python_dependencies,
    requirement_spec,
)
from perdura.infra.plugin.validation_rules import check_python_dependencies
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBrokerError

_UNDERWAY = frozenset(
    {PluginDependencyState.INSTALLING, PluginDependencyState.RESTARTING}
)


class HostPluginDependencyInstallation:
    """Install one Plugin's dependencies at a time, then start the Host again.

    ``absent_modules`` are the tool modules this Host withdrew at startup; a
    Plugin whose module is absent needs its installation even when its Python
    packages import. ``unusable`` names why the Host still could not use what
    was installed, so a restart never follows an installation that changes
    nothing.
    """

    def __init__(
        self,
        *,
        instance_dir: Path,
        process_registry: ProcessRegistry,
        absent_modules: Mapping[str, AbsentModule],
        unusable: Callable[[PluginManifest], str | None],
        restart_host: Callable[[str], None],
    ) -> None:
        self._instance_dir = instance_dir
        self._process_registry = process_registry
        self._absent = frozenset(
            module.installation for module in absent_modules.values()
        )
        self._unusable = unusable
        self._restart_host = restart_host
        self._attempts: dict[str, DashboardPluginDependencyView] = {}
        self._sender, self._receiver = create_memory_object_stream[PluginManifest](1)

    def view(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        attempt = self._attempts.get(manifest.name)
        if attempt is not None:
            return attempt
        satisfied = install_command_for(
            manifest.name
        ) not in self._absent and not check_python_dependencies(manifest)
        return DashboardPluginDependencyView(
            state=(
                PluginDependencyState.READY
                if satisfied
                else PluginDependencyState.MISSING
            ),
            requirements=_requirements(manifest),
        )

    def start(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        """Begin one installation; a repeated start joins the one underway."""

        current = self.view(manifest)
        if current.state in _UNDERWAY or current.state is PluginDependencyState.READY:
            return current
        for name, attempt in self._attempts.items():
            if attempt.state in _UNDERWAY:
                raise ValueError(
                    f"The dependencies of Plugin {name!r} are being installed; "
                    "start this installation when that one has finished"
                )
        started = self._record(
            manifest,
            PluginDependencyState.INSTALLING,
            stage=PluginDependencyInstallStage.PACKAGES,
        )
        self._sender.send_nowait(manifest)
        return started

    async def run(self) -> None:
        """Serve the started installations for the Host's life."""

        async with self._receiver:
            async for manifest in self._receiver:
                await self._install(manifest)

    async def _install(self, manifest: PluginManifest) -> None:
        try:
            installed = await to_thread.run_sync(
                partial(
                    install_plugin_python_dependencies,
                    instance_dir=self._instance_dir,
                    plugin=manifest,
                    run=self._run_command,
                    on_provisioning=partial(
                        self._record,
                        manifest,
                        PluginDependencyState.INSTALLING,
                        stage=PluginDependencyInstallStage.PROVISIONING,
                    ),
                )
            )
            reason = await to_thread.run_sync(self._unusable, manifest)
            if reason is not None:
                raise PluginDependencyInstallError(reason)
        except (OSError, PluginDependencyInstallError) as error:
            logger.warning(
                "[plugin-dependencies] installation failed; plugin={} reason={}",
                manifest.name,
                error,
            )
            self._record(manifest, PluginDependencyState.FAILED, failure=str(error))
            return
        logger.info(
            "[plugin-dependencies] installed; plugin={} requirements={}",
            manifest.name,
            installed.requirements,
        )
        self._record(manifest, PluginDependencyState.RESTARTING)
        self._restart_host(f"plugin={manifest.name}")

    def _run_command(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        env: Mapping[str, str] | None,
        **_: object,
    ) -> subprocess.CompletedProcess[str]:
        """Run one installer command as a Host process the Host can end."""

        try:
            completed = from_thread.run(
                partial(
                    self._process_registry.run,
                    tuple(argv),
                    env=None if env is None else dict(env),
                    timeout=timeout,
                )
            )
        except ProcessBrokerError as error:
            raise OSError(str(error)) from error
        return subprocess.CompletedProcess(
            argv,
            -1 if completed.returncode is None else completed.returncode,
            completed.stdout.decode("utf-8", errors="replace"),
            completed.stderr.decode("utf-8", errors="replace"),
        )

    def _record(
        self,
        manifest: PluginManifest,
        state: PluginDependencyState,
        *,
        stage: PluginDependencyInstallStage | None = None,
        failure: str | None = None,
    ) -> DashboardPluginDependencyView:
        view = DashboardPluginDependencyView(
            state=state,
            requirements=_requirements(manifest),
            stage=stage,
            failure=failure,
        )
        self._attempts[manifest.name] = view
        return view


def _requirements(manifest: PluginManifest) -> tuple[str, ...]:
    return tuple(map(requirement_spec, manifest.python_dependencies))


__all__ = ["HostPluginDependencyInstallation"]
