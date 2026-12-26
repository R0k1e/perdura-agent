"""The dependency installation of a Plugin, one Operation of the Host.

Started from the Dashboard or once at Host startup for an Instance-used Plugin
whose optional dependency is missing. After success the Host waits for running
code (up to 10 minutes) and restarts; Personal Context holds the Operation.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import CancelledError
from functools import partial
from pathlib import Path
from uuid import uuid4

import anyio
from anyio import from_thread, to_thread
from anyio.lowlevel import checkpoint
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution import syscall
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.handle_work import HandleWork, HandleWorkFailed
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin import permission
from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.gateway_catalog import build_setup_contract
from perdura.abi.plugin.im_profile import IMPluginConfig, missing_required_im_fields
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.tool.documentation_snapshot import AbsentModule
from perdura.app import context_actor_access as ctx_access
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.contracts.dashboard import plugins as plugin_views
from perdura.infra.plugin import python_dependencies as pydeps
from perdura.infra.plugin.validation_rules import check_python_dependencies
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBrokerError
from perdura.infra.runtime.effects.runner import run_beside
from perdura.infra.runtime.effects.running import RunningEffects
from perdura.infra.setup.playwright_runtime_probe import BROWSER_PLUGIN_NAME
from perdura.kernel.context import rows as ctx_rows
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowKind, RowPage
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import RecordSyscallRequest
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, PluginName
from pydantic import BaseModel, ValidationError

PLUGIN_DEPENDENCIES_INSTALL = syscall.SyscallName("plugin.dependencies.install")
DEPENDENCY_RESTART_WAIT_LIMIT_SECONDS = 600.0
_BROWSER_PREFIX = f"{BROWSER_TOOL_MODULE}."
_ROWS_READ_AT_ONCE = 64
_CONTEXT_READ_ERRORS = (
    ctx_access.ContextRuntimeUnavailableError,
    StoredRowInvalid,
    sqlite3.DatabaseError,
    OSError,
)
_SKIP_REASONS: Mapping[syscall.OperationOutcome | None, str] = {
    syscall.OperationOutcome.CANCELLED: (
        "earlier installation for the same requirements was cancelled"
    ),
    syscall.OperationOutcome.SUCCEEDED: (
        "still missing after prior success; not restarting in a loop"
    ),
}


def _requirements(manifest: PluginManifest) -> tuple[str, ...]:
    return tuple(map(pydeps.requirement_spec, manifest.python_dependencies))


def _install_guidance(manifest: PluginManifest) -> str:
    missing = ", ".join(_requirements(manifest))
    cmd = pydeps.install_command_for(manifest.name)
    return (
        f"plugin={manifest.name} missing={missing} install with `{cmd}` "
        "or from the Plugin page in the Dashboard"
    )


def _has_enabled_im_profile(
    values: object, spec: IMProviderSpec, *, retired: frozenset[str] = frozenset()
) -> bool:
    try:
        config = IMPluginConfig.model_validate(values)
    except ValidationError as error:
        logger.warning(
            "[plugin-dependencies] accounts of {} do not read: {}", spec.platform, error
        )
        return False
    contract = build_setup_contract(spec)
    login = spec.needs_interactive_login
    for profile in config.profiles:
        if not profile.enabled or profile.name in retired:
            continue
        if missing_required_im_fields(
            contract, fields=profile.fields, secret_refs=profile.secret_refs
        ):
            continue
        if login is None or not login(
            {**profile.fields, **{k: r.name for k, r in profile.secret_refs.items()}}
        ):
            return True
    return False


def _is_browser_operation(op: NativeOperationRecord) -> bool:
    return any(
        n is not None and str(n).startswith(_BROWSER_PREFIX)
        for n in (op.request.name, op.request.tool_name)
    )


def _grants_browser(rule: permission.ObjectPermissionRule) -> bool:
    return (
        isinstance(rule.object, permission.BrowserWorkspacePermissionObject)
        and rule.level is not permission.PermissionLevel.NONE
    )


def _newest_first[RowT: BaseModel](
    rows: ContextRows, kind: RowKind[RowT], *, lookup: tuple[str, str] | None = None
) -> Iterator[RowT | StoredRowInvalid]:
    page = RowPage(lookup=lookup, limit=_ROWS_READ_AT_ONCE, newest_first=True)
    while found := rows.readable(kind, page):
        for _number, row in found:
            yield row
        page = page._replace(before=found[-1][0])


def _any_sound[RowT: BaseModel](
    rows: ContextRows, kind: RowKind[RowT], match: Callable[[RowT], bool]
) -> bool:
    for row in _newest_first(rows, kind):
        if isinstance(row, StoredRowInvalid):
            logger.warning("[plugin-dependencies] skipping damaged row; {}", row)
        elif match(row):
            return True
    return False


def _context_uses_browser(rows: ContextRows) -> bool:
    try:
        if rows.get(ctx_rows.PLUGIN_CONFIGURATION, BROWSER_PLUGIN_NAME) is not None:
            return True
    except StoredRowInvalid as error:
        logger.warning("[plugin-dependencies] skipping damaged config; {}", error)
    return _any_sound(rows, ctx_rows.PERMISSION_RULE, _grants_browser) or _any_sound(
        rows, ctx_rows.OPERATION, _is_browser_operation
    )


def _context_is_running(rows: ContextRows) -> bool:
    busy = rows.count(
        ctx_rows.INFERENCE, *ctx_rows.INFERENCE.unfinished
    ) or has_open_code(rows)
    return bool(busy) and ctx_rows.context_of(rows).lifecycle is ContextLifecycle.OPEN


class HostPluginDependencyInstallation:
    """Install one Plugin's dependencies at a time, then start the Host again.

    ``absent_modules`` are tool modules withdrawn at startup; ``unusable`` names
    why the Host still could not use what was installed so restart never loops.
    """

    def __init__(
        self,
        *,
        instance_dir: Path,
        process_registry: ProcessRegistry,
        absent_modules: Mapping[str, AbsentModule],
        unusable: Callable[[PluginManifest], str | None],
        restart_host: Callable[[str], None],
        contexts: Callable[[], ctx_access.ContextActorAccess],
        subscribe_changes: Callable[[], ctx_access.ContextChangeSubscription],
        instance_state: Callable[[], InstanceRows],
        registry: PluginRegistry,
        personal_context: Callable[[], ContextId | None],
        clock: Callable[[], OccurredAt],
        auto_install: bool,
    ) -> None:
        self._instance_dir = instance_dir
        self._process_registry = process_registry
        self._absent = frozenset(m.installation for m in absent_modules.values())
        self._unusable = unusable
        self._restart_host = restart_host
        self._contexts = contexts
        self._subscribe_changes = subscribe_changes
        self._instance_state = instance_state
        self._registry = registry
        self._personal_context = personal_context
        self._clock = clock
        self._auto_install = auto_install
        self._running = RunningEffects()
        self._starting = anyio.Lock()
        self._stage = plugin_views.PluginDependencyInstallStage.PACKAGES
        self._restarts_for: str | None = None
        self._sender, self._receiver = anyio.create_memory_object_stream[
            tuple[str, ContextId, OperationId]
        ](16)

    def owns_operation(self, operation_id: OperationId) -> bool:
        context_id = self._personal_context()
        return context_id is not None and self._running.owns(context_id, operation_id)

    def _is_missing(self, manifest: PluginManifest) -> bool:
        return pydeps.install_command_for(manifest.name) in self._absent or bool(
            check_python_dependencies(manifest)
        )

    def _ready_contexts(self) -> set[ContextId]:
        return {
            entry.intent.context_id
            for entry in self._instance_state().contexts.entries
            if entry.phase is ContextProvisioningPhase.READY
        }

    async def _matching_contexts(
        self,
        question: Callable[[ContextRows], bool],
        *,
        purpose: str,
        context_ids: Iterable[ContextId] | None = None,
        stop_at_first: bool = False,
    ) -> set[ContextId]:
        found: set[ContextId] = set()
        for cid in self._ready_contexts() if context_ids is None else context_ids:
            try:
                if await self._contexts().read(cid, question):
                    found.add(cid)
                    if stop_at_first:
                        break
            except _CONTEXT_READ_ERRORS as error:
                logger.warning(
                    "[plugin-dependencies] unreadable Context ({}): {} {}",
                    purpose,
                    cid,
                    error,
                )
        return found

    async def view(
        self, manifest: PluginManifest
    ) -> plugin_views.DashboardPluginDependencyView:
        stated = partial(
            plugin_views.DashboardPluginDependencyView,
            requirements=_requirements(manifest),
        )
        state_cls = plugin_views.PluginDependencyState
        if self._restarts_for == manifest.name:
            return stated(state=state_cls.RESTARTING)
        underway = await self._underway()
        if underway is not None and _plugin_of(underway) == manifest.name:
            return stated(state=state_cls.INSTALLING, stage=self._stage)
        if not self._is_missing(manifest):
            return stated(state=state_cls.READY)
        last = await self._newest_of(manifest)
        if (
            last is None
            or last.error is None
            or last.outcome is syscall.OperationOutcome.CANCELLED
        ):
            return stated(state=state_cls.MISSING)
        return stated(
            state=state_cls.FAILED,
            failure=(
                "The Host stopped before this installation ended. Nothing it left "
                "half-installed is used."
                if last.outcome is syscall.OperationOutcome.OUTCOME_UNKNOWN
                else last.error.developer.summary
            ),
        )

    async def start(
        self, manifest: PluginManifest
    ) -> plugin_views.DashboardPluginDependencyView:
        """Begin one installation; a repeated start joins the one underway."""

        async with self._starting:
            current = await self.view(manifest)
            if current.state not in {
                plugin_views.PluginDependencyState.MISSING,
                plugin_views.PluginDependencyState.FAILED,
            }:
                return current
            underway = await self._underway()
            if underway is not None or self._restarts_for is not None:
                name = self._restarts_for if underway is None else _plugin_of(underway)
                raise ValueError(
                    f"The dependencies of Plugin {name!r} are being installed; "
                    "start this installation when that one has finished"
                )
            self._stage = plugin_views.PluginDependencyInstallStage.PACKAGES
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

    async def cancel(
        self, manifest: PluginManifest
    ) -> plugin_views.DashboardPluginDependencyView:
        """Stop this Plugin's installation; one that has ended stays as it ended."""

        underway = await self._underway()
        if underway is not None and _plugin_of(underway) == manifest.name:
            await self._running.cancel(underway.operation_id)
            logger.info(
                "[plugin-dependencies] cancelled; {}", _install_guidance(manifest)
            )
        return await self.view(manifest)

    async def run(self) -> None:
        """Auto-install missing used dependencies once and restart after each success."""

        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(self._restart_loop)
                if self._auto_install:
                    tasks.start_soon(self._auto_install_used_missing)
        finally:
            if (context_id := self._personal_context()) is not None:
                await self._running.release_context(context_id)

    async def _restart_loop(self) -> None:
        async with self._receiver:
            async for name, context_id, operation_id in self._receiver:
                settled = await self._wait_until_ended(context_id, operation_id)
                if (
                    settled is not None
                    and settled.outcome is syscall.OperationOutcome.SUCCEEDED
                    and self._restarts_for == name
                ):
                    await self._wait_for_running_code(name)
                    self._restart_host(f"plugin={name}")
                elif self._restarts_for == name:
                    self._restarts_for = None

    async def _auto_install_used_missing(self) -> None:
        """Start the existing installation once per Host start when policy allows."""

        personal_id = self._personal_context()
        if personal_id is None:
            return
        gateways = {s.platform: s for s in self._registry.list_gateway_specs()}
        candidates = sorted(
            (
                r.manifest
                for r in self._registry.list_plugin_packages()
                if r.manifest.python_dependencies and self._is_missing(r.manifest)
            ),
            key=lambda m: (m.name not in gateways, m.name),
        )
        for manifest in candidates:
            try:
                previous = await self._newest_of(manifest)
            except _CONTEXT_READ_ERRORS as error:
                logger.warning(
                    "[plugin-dependencies] unreadable history {}: {}",
                    manifest.name,
                    error,
                )
                continue
            if previous is not None and previous.outcome is None:
                if self.owns_operation(previous.operation_id):
                    continue
                previous = await self._wait_until_ended(
                    personal_id, previous.operation_id
                )
            if (
                previous is not None
                and _recorded_requirements(previous) == _requirements(manifest)
                and (skip := _SKIP_REASONS.get(previous.outcome)) is not None
            ):
                logger.warning(
                    "[plugin-dependencies] skip auto-install ({}); {}",
                    skip,
                    _install_guidance(manifest),
                )
                continue
            if not await self._instance_uses_plugin(
                manifest.name, gateways.get(manifest.name)
            ):
                continue
            logger.info("[plugin-dependencies] auto-installing {}", manifest.name)
            try:
                view = await self.start(manifest)
            except ValueError as error:
                logger.info(
                    "[plugin-dependencies] deferred {}: {}", manifest.name, error
                )
                continue
            if view.state is plugin_views.PluginDependencyState.RESTARTING:
                return
            if view.state is not plugin_views.PluginDependencyState.INSTALLING:
                continue
            if (recorded := await self._newest_of(manifest)) is None:
                continue
            settled = await self._wait_until_ended(personal_id, recorded.operation_id)
            if (
                settled is not None
                and settled.outcome is syscall.OperationOutcome.SUCCEEDED
            ):
                return

    async def _instance_uses_plugin(
        self, plugin_name: str, spec: IMProviderSpec | None = None
    ) -> bool:
        """Decide strictly by committed facts whether this Instance uses ``plugin_name``."""

        state = self._instance_state()
        committed = state.plugins.config_for(PluginName(plugin_name))
        if plugin_name == BROWSER_PLUGIN_NAME:
            return committed is not None or bool(
                await self._matching_contexts(
                    _context_uses_browser, purpose="browser usage", stop_at_first=True
                )
            )
        spec = spec or {s.platform: s for s in self._registry.list_gateway_specs()}.get(
            plugin_name
        )
        if spec is None:
            return False
        retired = frozenset(
            p.connection_name
            for p in state.gateways.profiles
            if p.owner.scope is OwnerScopeKind.INSTANCE
            and p.platform == plugin_name
            and p.retired
        )
        if committed is not None and _has_enabled_im_profile(
            committed.values, spec, retired=retired
        ):
            return True

        def uses_im(rows: ContextRows) -> bool:
            return (
                rows.get(ctx_rows.PLUGIN_DISABLED, plugin_name) is None
                and (local := rows.get(ctx_rows.PLUGIN_CONFIGURATION, plugin_name))
                is not None
                and _has_enabled_im_profile(local.config.values, spec)
            )

        return bool(
            await self._matching_contexts(
                uses_im, purpose=f"{plugin_name} usage", stop_at_first=True
            )
        )

    async def _wait_for_running_code(self, plugin: str) -> None:
        """Wait until running code finishes, or at most 10 minutes before restarting."""

        subscription = self._subscribe_changes()
        logged = False
        running: set[ContextId] = set()
        limit = int(DEPENDENCY_RESTART_WAIT_LIMIT_SECONDS)
        try:
            with anyio.move_on_after(DEPENDENCY_RESTART_WAIT_LIMIT_SECONDS) as scope:
                known = self._ready_contexts()
                to_check = known
                while running := await self._matching_contexts(
                    _context_is_running, purpose="running code", context_ids=to_check
                ):
                    if not logged:
                        logger.info(
                            "[plugin-dependencies] waiting for running code (max {}s); "
                            "plugin={} contexts={}",
                            limit,
                            plugin,
                            [str(c) for c in running],
                        )
                        logged = True
                    changes = await subscription.receive()
                    current = self._ready_contexts()
                    to_check = (
                        (running | changes.contexts | (current - known)) & current
                        if changes.contexts or changes.unscoped
                        else current
                    )
                    known = current
            if scope.cancelled_caught:
                logger.warning(
                    "[plugin-dependencies] restart wait limit reached ({}s); "
                    "restarting with running Contexts; plugin={} contexts={}",
                    limit,
                    plugin,
                    [str(c) for c in running],
                )
        finally:
            await subscription.aclose()

    async def _wait_until_ended(
        self, context_id: ContextId, operation_id: OperationId
    ) -> NativeOperationRecord | None:
        subscription = self._contexts().subscribe(context_id)
        try:
            while True:
                row = await self._contexts().read(
                    context_id,
                    lambda rows: rows.get(ctx_rows.OPERATION, str(operation_id)),
                )
                if row is None or row.phase is syscall.OperationPhase.SETTLED:
                    return row
                await subscription.receive()
        finally:
            await subscription.aclose()

    async def _underway(self) -> NativeOperationRecord | None:
        """The installation that has not ended. It is the newest: one runs at a time."""

        newest = await self._newest(lambda _: True)
        return None if newest is None or newest.outcome is not None else newest

    async def _newest_of(
        self, manifest: PluginManifest
    ) -> NativeOperationRecord | None:
        return await self._newest(
            lambda installation: _plugin_of(installation) == manifest.name
        )

    async def _newest(
        self, wanted: Callable[[NativeOperationRecord], bool]
    ) -> NativeOperationRecord | None:
        def newest(rows: ContextRows) -> NativeOperationRecord | None:
            asked = ("host_call", str(PLUGIN_DEPENDENCIES_INSTALL))
            return next(
                (
                    installation
                    for installation in _newest_first(
                        rows, ctx_rows.OPERATION, lookup=asked
                    )
                    if not isinstance(installation, StoredRowInvalid)
                    and wanted(installation)
                ),
                None,
            )

        return await self._contexts().read(self._require_personal_context(), newest)

    def _require_personal_context(self) -> ContextId:
        if (context_id := self._personal_context()) is None:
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
            origin=syscall.HostOperationOrigin(),
            request=syscall.SyscallRequest(
                name=PLUGIN_DEPENDENCIES_INSTALL,
                arguments={
                    "plugin": manifest.name,
                    "version": manifest.version,
                    "requirements": list(_requirements(manifest)),
                },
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
                    pydeps.install_plugin_python_dependencies,
                    instance_dir=self._instance_dir,
                    plugin=manifest,
                    run=self._run_command,
                    on_provisioning=self._provisioning,
                )
            )
            reason = await to_thread.run_sync(self._unusable, manifest)
            if reason is not None:
                raise pydeps.PluginDependencyInstallError(reason)
        except (OSError, pydeps.PluginDependencyInstallError) as error:
            # A stopped installer fails too, and then the stop is its end.
            await checkpoint()
            logger.warning(
                "[plugin-dependencies] failed; reason={} {}",
                error,
                _install_guidance(manifest),
            )
            raise HandleWorkFailed(
                outcome=syscall.OperationOutcome.FAILED,
                error=syscall.SyscallError(
                    category=syscall.SyscallErrorCategory.EXTERNAL,
                    code=syscall.SyscallErrorCode("plugin_dependencies_not_installed"),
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
        self._stage = plugin_views.PluginDependencyInstallStage.PROVISIONING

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


def _recorded_requirements(operation: NativeOperationRecord) -> tuple[str, ...] | None:
    arguments = operation.request.arguments
    raw = arguments.get("requirements") if isinstance(arguments, dict) else None
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return tuple(raw)
    return None


__all__ = [
    "DEPENDENCY_RESTART_WAIT_LIMIT_SECONDS",
    "PLUGIN_DEPENDENCIES_INSTALL",
    "HostPluginDependencyInstallation",
]
