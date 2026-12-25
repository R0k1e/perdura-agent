"""The dependency installation of a Plugin, one Operation of the Host.

A person starts it from the Dashboard. It runs beside the Host's work through
the same installer as `perdura plugin-deps install`, and the Host starts again
once it succeeds: tool modules and Plugin registrations are resolved at
startup, so only a new Host declares what became available. The Personal
Context holds the Operation, which states whether an installation runs and why
the last one failed, also after a Host that died with it.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import CancelledError
from functools import partial
from pathlib import Path
from uuid import uuid4

from anyio import Lock, create_memory_object_stream, from_thread, to_thread
from anyio.lowlevel import checkpoint
from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.handle_work import HandleWork, HandleWorkFailed
from perdura.abi.execution.syscall import (
    HostOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.tool.documentation_snapshot import AbsentModule
from perdura.app.context_actor_access import ContextActorAccess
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
from perdura.infra.runtime.effects.runner import run_beside
from perdura.infra.runtime.effects.running import RunningEffects
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.rows import RowPage
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import RecordSyscallRequest
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import ContextId, OccurredAt, OperationId

PLUGIN_DEPENDENCIES_INSTALL = SyscallName("plugin.dependencies.install")
_INSTALLATIONS_READ_AT_ONCE = 16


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
        contexts: Callable[[], ContextActorAccess],
        personal_context: Callable[[], ContextId | None],
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._instance_dir = instance_dir
        self._process_registry = process_registry
        self._absent = frozenset(
            module.installation for module in absent_modules.values()
        )
        self._unusable = unusable
        self._restart_host = restart_host
        self._contexts = contexts
        self._personal_context = personal_context
        self._clock = clock
        self._running = RunningEffects()
        self._starting = Lock()
        self._stage = PluginDependencyInstallStage.PACKAGES
        self._restarts_for: str | None = None
        self._sender, self._receiver = create_memory_object_stream[
            tuple[str, ContextId, OperationId]
        ](16)

    def owns_operation(self, operation_id: OperationId) -> bool:
        context_id = self._personal_context()
        return context_id is not None and self._running.owns(context_id, operation_id)

    async def view(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        requirements = tuple(map(requirement_spec, manifest.python_dependencies))

        def stated(
            state: PluginDependencyState,
            *,
            stage: PluginDependencyInstallStage | None = None,
            failure: str | None = None,
        ) -> DashboardPluginDependencyView:
            return DashboardPluginDependencyView(
                state=state, requirements=requirements, stage=stage, failure=failure
            )

        if self._restarts_for == manifest.name:
            return stated(PluginDependencyState.RESTARTING)
        underway = await self._underway()
        if underway is not None and _plugin_of(underway) == manifest.name:
            return stated(PluginDependencyState.INSTALLING, stage=self._stage)
        if install_command_for(
            manifest.name
        ) not in self._absent and not check_python_dependencies(manifest):
            return stated(PluginDependencyState.READY)
        last = await self._newest(
            lambda installation: _plugin_of(installation) == manifest.name
        )
        if (
            last is None
            or last.error is None
            or last.outcome is OperationOutcome.CANCELLED
        ):
            return stated(PluginDependencyState.MISSING)
        return stated(
            PluginDependencyState.FAILED,
            failure=(
                "The Host stopped before this installation ended. Nothing it left "
                "half-installed is used."
                if last.outcome is OperationOutcome.OUTCOME_UNKNOWN
                else last.error.developer.summary
            ),
        )

    async def start(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        """Begin one installation; a repeated start joins the one underway."""

        async with self._starting:
            current = await self.view(manifest)
            if current.state not in {
                PluginDependencyState.MISSING,
                PluginDependencyState.FAILED,
            }:
                return current
            underway = await self._underway()
            if underway is not None or self._restarts_for is not None:
                name = self._restarts_for if underway is None else _plugin_of(underway)
                raise ValueError(
                    f"The dependencies of Plugin {name!r} are being installed; "
                    "start this installation when that one has finished"
                )
            self._stage = PluginDependencyInstallStage.PACKAGES
            request = self._request(manifest)
            await run_beside(
                self._running,
                self._contexts(),
                self._clock,
                request,
                HandleWork(handle={}, run=partial(self._install, manifest)),
            )
            await self._sender.send(
                (manifest.name, request.context_id, request.operation_id)
            )
            return await self.view(manifest)

    async def cancel(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        """Stop this Plugin's installation; one that has ended stays as it ended."""

        underway = await self._underway()
        if underway is not None and _plugin_of(underway) == manifest.name:
            await self._running.cancel(underway.operation_id)
        return await self.view(manifest)

    async def run(self) -> None:
        """Start the Host again after each installation that succeeded."""

        try:
            async with self._receiver:
                async for name, context_id, operation_id in self._receiver:
                    settled = await self._wait_until_ended(context_id, operation_id)
                    if (
                        settled is not None
                        and settled.outcome is OperationOutcome.SUCCEEDED
                        and self._restarts_for == name
                    ):
                        self._restart_host(f"plugin={name}")
                    elif self._restarts_for == name:
                        self._restarts_for = None
        finally:
            context_id = self._personal_context()
            if context_id is not None:
                await self._running.release_context(context_id)

    async def _wait_until_ended(
        self, context_id: ContextId, operation_id: OperationId
    ) -> NativeOperationRecord | None:
        subscription = self._contexts().subscribe(context_id)
        try:
            while True:
                row = await self._contexts().read(
                    context_id, lambda rows: rows.get(OPERATION, str(operation_id))
                )
                if row is None or row.phase is OperationPhase.SETTLED:
                    return row
                await subscription.receive()
        finally:
            await subscription.aclose()

    async def _underway(self) -> NativeOperationRecord | None:
        """The installation that has not ended. It is the newest: one runs at a time."""

        newest = await self._newest(lambda _: True)
        return None if newest is None or newest.outcome is not None else newest

    async def _newest(
        self, wanted: Callable[[NativeOperationRecord], bool]
    ) -> NativeOperationRecord | None:
        def newest(rows: ContextRows) -> NativeOperationRecord | None:
            page = RowPage(
                lookup=("host_call", PLUGIN_DEPENDENCIES_INSTALL),
                limit=_INSTALLATIONS_READ_AT_ONCE,
                newest_first=True,
            )
            while installations := rows.sound(OPERATION, page):
                for _number, installation in installations:
                    if wanted(installation):
                        return installation
                page = page._replace(before=installations[-1][0])
            return None

        return await self._contexts().read(self._require_personal_context(), newest)

    def _require_personal_context(self) -> ContextId:
        context_id = self._personal_context()
        if context_id is None:
            raise ValueError(
                "Plugin dependencies install once the Personal Context exists"
            )
        return context_id

    def _request(self, manifest: PluginManifest) -> RecordSyscallRequest:
        context_id = self._require_personal_context()
        operation_id = OperationId(f"plugin-dependencies:{uuid4().hex}")
        return RecordSyscallRequest(
            operation_id=operation_id,
            context_id=context_id,
            run_id=None,
            origin=HostOperationOrigin(),
            request=SyscallRequest(
                name=PLUGIN_DEPENDENCIES_INSTALL,
                arguments={"plugin": manifest.name, "version": manifest.version},
                result_authority=MessageAuthority.RUNTIME,
            ),
            message_id=derive_message_id(
                derive_syscall_command_id(operation_id, "request"), 0
            ),
            occurred_at=self._clock(),
            deadline_at=None,
            host_handle_source_operation_id=None,
        )

    async def _install(self, manifest: PluginManifest) -> JsonValue:
        try:
            installed = await to_thread.run_sync(
                partial(
                    install_plugin_python_dependencies,
                    instance_dir=self._instance_dir,
                    plugin=manifest,
                    run=self._run_command,
                    on_provisioning=self._provisioning,
                )
            )
            reason = await to_thread.run_sync(self._unusable, manifest)
            if reason is not None:
                raise PluginDependencyInstallError(reason)
        except (OSError, PluginDependencyInstallError) as error:
            # A stopped installer fails too, and then the stop is its end.
            await checkpoint()
            logger.warning(
                "[plugin-dependencies] installation failed; plugin={} reason={}",
                manifest.name,
                error,
            )
            raise HandleWorkFailed(
                outcome=OperationOutcome.FAILED,
                error=SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("plugin_dependencies_not_installed"),
                    developer=DeveloperDiagnostic(summary=str(error)),
                    agent_sentence=stated_text_sentence(
                        None,
                        str(error),
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This installation",
                    ),
                    details={"plugin": manifest.name},
                ),
            ) from error
        logger.info(
            "[plugin-dependencies] installed; plugin={} requirements={}",
            manifest.name,
            installed.requirements,
        )
        self._restarts_for = manifest.name
        return {"requirements": list(installed.requirements)}

    def _provisioning(self) -> None:
        self._stage = PluginDependencyInstallStage.PROVISIONING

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
        except (ProcessBrokerError, CancelledError) as error:
            raise OSError(str(error)) from error
        return subprocess.CompletedProcess(
            argv,
            -1 if completed.returncode is None else completed.returncode,
            completed.stdout.decode("utf-8", errors="replace"),
            completed.stderr.decode("utf-8", errors="replace"),
        )


def _plugin_of(operation: NativeOperationRecord) -> str | None:
    arguments = operation.request.arguments
    name = arguments.get("plugin") if isinstance(arguments, dict) else None
    return name if isinstance(name, str) else None


__all__ = ["PLUGIN_DEPENDENCIES_INSTALL", "HostPluginDependencyInstallation"]
