from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
from collections.abc import Iterable
from pathlib import Path

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.app.plugin.package import CanonicalPluginPackage
from perdura.contracts.config.models import RuntimeCheckResult, RuntimeCheckStatus
from perdura.infra.config.paths import (
    PerduraPaths,
    ensure_instance_dir,
    resolve_perdura_paths,
)
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreGenerationRejected,
    InstanceStoreInspection,
    inspect_instance_store_generation_sync,
)
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    retained_declaration_keys,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.plugin.python_dependencies import activate_plugin_python_site
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugin_package_members,
    shipped_builtin_plugin_packages,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.process_scratch import open_process_scratch
from perdura.infra.runtime.sandbox.boundary_notice import process_boundary_notice
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
)
from perdura.infra.setup.playwright_runtime_probe import (
    CHROMIUM_INSTALL_ACTION,
    PlaywrightProbeStatus,
    PlaywrightRuntimeProbe,
    SubprocessPlaywrightRuntimeProbe,
)
from perdura.primitive.durable_io import PublicationMode, write_bytes

PREPARE_SYSTEM_COMMAND = "./scripts/install.sh --prepare-system"
# Only these name something administrator preparation installs. Every other
# unavailable reason survives preparation, so offering it again sends the
# operator round the same command.
_PREPARATION_REPAIRS: frozenset[ProcessBoundaryDegradationCode] = frozenset(
    {
        ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
        ProcessBoundaryDegradationCode.CONSTRUCTOR_NOT_PREPARED,
        ProcessBoundaryDegradationCode.USERNS_RESTRICTED_WITHOUT_PROFILE,
    }
)
_REFUSED_BY_THIS_HOST: frozenset[ProcessBoundaryDegradationCode] = frozenset(
    {
        ProcessBoundaryDegradationCode.PROBE_FAILED,
        ProcessBoundaryDegradationCode.PROBE_TIMEOUT,
        ProcessBoundaryDegradationCode.EXECUTION_DENIED,
        ProcessBoundaryDegradationCode.HOME_PROBE_FAILED,
        ProcessBoundaryDegradationCode.GATEWAY_PROBE_FAILED,
    }
)
_REFUSED_NEXT_ACTION = (
    "Preparation is already in place, so rerunning it will not help. This kernel, "
    "container or security policy refused the sandbox probe: resolve the failure "
    "it reports, for example by allowing unprivileged user namespaces, then restart "
    "the Host."
)


def _preparation_repairs(boundary: ResolvedProcessBoundary) -> bool:
    return (
        boundary.degradation is None
        or boundary.degradation.code in _PREPARATION_REPAIRS
    )


def _command_check(name: str, command: str, fix: str) -> RuntimeCheckResult:
    resolved = shutil.which(command)
    if resolved is not None:
        return RuntimeCheckResult(
            name=name,
            status=RuntimeCheckStatus.OK,
            detail=resolved,
        )
    return RuntimeCheckResult(
        name=name,
        status=RuntimeCheckStatus.MISSING,
        reason=f"{command!r} was not found in PATH",
        fix=fix,
    )


def _instance_writable_check(paths: PerduraPaths) -> RuntimeCheckResult:
    ensure_instance_dir(paths)
    probe = paths.instance_dir / ".write-check"
    try:
        probe.write_text("ok\n", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        return RuntimeCheckResult(
            name="instance-dir",
            status=RuntimeCheckStatus.FAILED,
            detail=str(paths.instance_dir),
            reason=str(exc),
            fix=f"Ensure {paths.instance_dir} is writable.",
        )
    return RuntimeCheckResult(
        name="instance-dir",
        status=RuntimeCheckStatus.OK,
        detail=str(paths.instance_dir),
    )


INSTANCE_STORE_CHECK = "instance-store"


def instance_store_check(instance_dir: Path) -> RuntimeCheckResult:
    """Whether this build opens the Instance store, inspected read-only.

    It runs the generation gate Host start runs, without opening a store or
    taking the Instance lock, so a store the next start refuses is reported
    before anyone starts the Host. The store of one damaged Context does not
    refuse the start, so it is named as the reason of a passing check.
    """

    return inspect_instance_store(instance_dir)[0]


def inspect_instance_store(
    instance_dir: Path,
) -> tuple[RuntimeCheckResult, InstanceStoreInspection | None]:
    """The store check with what it read, ``None`` when the store is refused."""

    try:
        inspection = inspect_instance_store_generation_sync(instance_dir)
    except InstanceStoreGenerationRejected as error:
        return RuntimeCheckResult(
            name=INSTANCE_STORE_CHECK,
            status=RuntimeCheckStatus.FAILED,
            detail=str(instance_dir),
            reason="; ".join(
                f"{violation.relative_path.as_posix()}: {violation.reason}"
                for violation in error.violations
            ),
            fix=error.recovery,
        ), None
    return RuntimeCheckResult(
        name=INSTANCE_STORE_CHECK,
        status=RuntimeCheckStatus.OK,
        detail=str(instance_dir),
        reason="; ".join(
            f"{item.relative_path.as_posix()}: {item.reason}"
            for item in inspection.diagnostics
        )
        or None,
    ), inspection


def missing_dashboard_assets(
    dashboard_assets_dir: Path,
    plugin_ui_entries: Iterable[tuple[str, str, bool]],
) -> tuple[str, ...]:
    """Names of dashboard artifacts that are absent.

    Two callers need this with different plugin sources: the static runtime
    check enumerates built-in packages before a kernel exists, while health
    diagnostics enumerate the registrations of a running kernel. Only the plugin
    source differs, so the artifact rules live here once.
    """

    compiled_assets_dir = dashboard_assets_dir / "assets"
    missing: list[str] = []
    if not (dashboard_assets_dir / "index.html").exists():
        missing.append("index.html")
    if not compiled_assets_dir.exists() or not any(compiled_assets_dir.glob("*.js")):
        missing.append("assets/*.js")
    if not compiled_assets_dir.exists() or not any(compiled_assets_dir.glob("*.css")):
        missing.append("assets/*.css")
    for plugin_name, entry_name, present in plugin_ui_entries:
        if not present:
            missing.append(f"{plugin_name}:{entry_name}")
    return tuple(missing)


def _builtin_plugin_ui_entries(
    plugins: Iterable[CanonicalPluginPackage],
) -> Iterable[tuple[str, str, bool]]:
    for plugin in plugins:
        view = plugin.manifest.ui
        if view is None:
            continue
        yield (
            str(plugin.manifest.name),
            Path(view.path).name,
            Path(view.path).as_posix() in builtin_plugin_package_members(plugin),
        )


def _dashboard_check(
    paths: PerduraPaths,
    dashboard_assets_dir: Path,
) -> RuntimeCheckResult:
    del paths
    missing = missing_dashboard_assets(
        dashboard_assets_dir,
        _builtin_plugin_ui_entries(shipped_builtin_plugin_packages()),
    )
    if missing:
        return RuntimeCheckResult(
            name="dashboard-build",
            status=RuntimeCheckStatus.MISSING,
            reason=f"Missing dashboard artifacts: {', '.join(missing)}",
            fix=(
                "Run npm ci && npm --workspace perdura-dashboard-web run build, "
                "or rerun ./scripts/install.sh without --skip-dashboard."
            ),
        )
    return RuntimeCheckResult(
        name="dashboard-build",
        status=RuntimeCheckStatus.OK,
        detail=str(dashboard_assets_dir),
    )


def _playwright_check(probe: PlaywrightRuntimeProbe) -> RuntimeCheckResult:
    if importlib.util.find_spec("playwright") is None:
        return RuntimeCheckResult(
            name="playwright",
            status=RuntimeCheckStatus.OPTIONAL_UNAVAILABLE,
            reason="Python package 'playwright' is not importable.",
            fix=CHROMIUM_INSTALL_ACTION,
        )
    result = probe.probe()
    if result.status is PlaywrightProbeStatus.FAILED:
        return RuntimeCheckResult(
            name="playwright",
            status=RuntimeCheckStatus.OPTIONAL_UNAVAILABLE,
            detail=f"package_version={result.package_version}",
            reason=result.reason,
            fix=CHROMIUM_INSTALL_ACTION,
        )
    return RuntimeCheckResult(
        name="playwright",
        status=RuntimeCheckStatus.OK,
        detail=(
            f"package_version={result.package_version} "
            f"executable_path={result.executable_path}"
        ),
    )


async def _resolve_process_boundary(instance_dir: Path) -> ResolvedProcessBoundary:
    cache_root = instance_cache_root(instance_dir)
    with (
        InstanceCache.open(
            cache_root,
            keep={
                PLUGIN_DECLARATIONS_AREA: retained_declaration_keys(cache_root),
                EXTERNAL_CATALOG_AREA: (MANIFEST_CACHE_KEY,),
            },
        ) as instance_cache,
        open_process_scratch(instance_cache) as scratch,
    ):
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            try:
                return await ProcessBoundaryResolver(
                    registry, scratch=scratch
                ).resolve()
            finally:
                await registry.shutdown_all()


def sandbox_check(
    boundary: ResolvedProcessBoundary,
    in_force_boundary: ResolvedProcessBoundary | None = None,
) -> RuntimeCheckResult:
    required = {
        ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
        ProcessBoundaryGuarantee.NETWORK_ISOLATION,
    }
    if boundary.kind is ProcessBoundaryKind.BWRAP:
        required.update(
            (
                ProcessBoundaryGuarantee.COPY_ON_WRITE_HOME,
                ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY,
                ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK,
            )
        )
    missing = sorted(
        guarantee.value for guarantee in required.difference(boundary.guarantees)
    )
    ready = not missing and boundary.degradation is None
    if ready and in_force_boundary is not None and in_force_boundary.isolation_released:
        return RuntimeCheckResult(
            name="sandbox",
            status=RuntimeCheckStatus.MISSING,
            code=ProcessBoundaryDegradationCode.RESTART_REQUIRED,
            detail=boundary.describe(),
            reason=(
                "The sandbox is now available. Runs still have no system sandbox "
                "until the Host restarts. Perdura's own write-scope checks remain."
            ),
            fix="",
        )
    detail = boundary.describe()
    reason = (
        None
        if ready
        else (
            boundary.degradation.detail
            if boundary.degradation is not None
            else "The real launch probes did not prove: " + ", ".join(missing)
        )
    )
    if not ready and boundary.isolation_released:
        reason = f"{reason}. full-access runs with no OS sandbox."
    repairs = _preparation_repairs(boundary)
    if (
        not ready
        and boundary.degradation is not None
        and (boundary.degradation.code in _REFUSED_BY_THIS_HOST)
    ):
        reason = f"{reason}\n{_REFUSED_NEXT_ACTION}"
    if not ready:
        reason = f"{reason}\n{process_boundary_notice(boundary)}"
    return RuntimeCheckResult(
        name="sandbox",
        code=None if boundary.degradation is None else boundary.degradation.code,
        requires_sudo=not ready and bool(repairs),
        status=RuntimeCheckStatus.OK if ready else RuntimeCheckStatus.MISSING,
        detail=detail,
        reason=reason,
        fix=None if ready else PREPARE_SYSTEM_COMMAND if repairs else "",
    )


def sandbox_summary(
    boundary: ResolvedProcessBoundary, check: RuntimeCheckResult
) -> dict[str, str | None]:
    """What a person reads about how jobs run here, and what to do about it."""
    if check.status is RuntimeCheckStatus.OK:
        return {
            "state": "available",
            "reason": None,
            "statement": "Jobs run inside the sandbox.",
            "next_action": None,
        }
    if boundary.isolation_released:
        state = "unsandboxed"
        statement = "full-access runs with no OS sandbox."
    else:
        state = "degraded"
        statement = (
            "No system sandbox. Perdura's own write-scope checks remain. "
            f"Prepare the host with {PREPARE_SYSTEM_COMMAND}."
        )
    if _preparation_repairs(boundary):
        next_action = (
            f"Run {PREPARE_SYSTEM_COMMAND} (needs sudo), then restart the Host."
        )
    elif check.code in _REFUSED_BY_THIS_HOST:
        next_action = _REFUSED_NEXT_ACTION
    else:
        next_action = None
    return {
        "state": state,
        "reason": None if check.code is None else check.code.value,
        "statement": statement,
        "next_action": next_action,
    }


def record_host_sandbox_status(
    runtime_status_path: Path, boundary: ResolvedProcessBoundary
) -> None:
    """Record the sandbox a starting Host resolved in retained diagnostics.

    The install check writes the whole status file; a Host start replaces only
    its `sandbox` summary, because the boundary it resolved is the one its Tasks
    run under. A file that is not a JSON object is replaced by the summary alone.
    """

    try:
        recorded = json.loads(runtime_status_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        recorded = None
    payload = recorded if isinstance(recorded, dict) else {}
    payload["sandbox"] = sandbox_summary(boundary, sandbox_check(boundary))
    write_bytes(
        runtime_status_path,
        (json.dumps(payload, indent=2) + "\n").encode("utf-8"),
        permissions=0o644,
        mode=PublicationMode.REPLACE,
    )


def run_runtime_checks(
    paths: PerduraPaths | None,
    *,
    dashboard_assets_dir: Path,
    playwright_probe: PlaywrightRuntimeProbe,
    process_boundary: ResolvedProcessBoundary | None = None,
    in_force_boundary: ResolvedProcessBoundary | None = None,
) -> list[RuntimeCheckResult]:
    resolved_paths = paths or resolve_perdura_paths()
    checks = [
        RuntimeCheckResult(
            name="python",
            status=RuntimeCheckStatus.OK,
            detail=sys.executable,
        ),
        _command_check("uv", "uv", "Install uv or rerun ./scripts/install.sh."),
        _playwright_check(playwright_probe),
        sandbox_check(
            process_boundary
            if process_boundary is not None
            else asyncio.run(_resolve_process_boundary(resolved_paths.instance_dir)),
            in_force_boundary,
        ),
        _dashboard_check(resolved_paths, dashboard_assets_dir),
        _instance_writable_check(resolved_paths),
        instance_store_check(resolved_paths.instance_dir),
    ]
    core_members = tuple(
        check for check in checks if check.name in {"python", "uv", "instance-dir"}
    )
    failed_core = tuple(
        check for check in core_members if check.status is not RuntimeCheckStatus.OK
    )
    core = RuntimeCheckResult(
        name="core",
        status=RuntimeCheckStatus.MISSING if failed_core else RuntimeCheckStatus.OK,
        detail="Python, uv and writable instance directory verified."
        if not failed_core
        else None,
        reason="; ".join(
            f"{check.name}: {check.reason or check.detail}" for check in failed_core
        )
        or None,
        fix="./scripts/install.sh" if failed_core else None,
    )
    return [core, *checks]


def main(*, dashboard_assets_dir: Path) -> int:
    paths = resolve_perdura_paths()
    ensure_instance_dir(paths)
    activate_plugin_python_site(paths.instance_dir)
    boundary = asyncio.run(_resolve_process_boundary(paths.instance_dir))
    checks = run_runtime_checks(
        paths,
        dashboard_assets_dir=dashboard_assets_dir,
        playwright_probe=SubprocessPlaywrightRuntimeProbe(),
        process_boundary=boundary,
    )
    sandbox = next(check for check in checks if check.name == "sandbox")
    summary = sandbox_summary(boundary, sandbox)
    status = "ok"
    if any(
        check.status
        not in {RuntimeCheckStatus.OK, RuntimeCheckStatus.OPTIONAL_UNAVAILABLE}
        for check in checks
    ):
        status = "incomplete"
    core = next(check for check in checks if check.name == "core")
    payload = {
        "status": status,
        "core_installed": core.status is RuntimeCheckStatus.OK,
        "sandbox": summary,
        "checks": [check.model_dump(mode="json") for check in checks],
    }
    paths.runtime_status_path.write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
    )
    print(paths.runtime_status_path)
    if sandbox.status is RuntimeCheckStatus.OK:
        print("sandbox=available")
    else:
        reason = sandbox.code.value if sandbox.code is not None else "probe_failed"
        print(f"sandbox=unavailable reason={reason}")
        print(f"sandbox_statement={summary['statement']}")
        print(f"sandbox_next_action={summary['next_action'] or ''}")
    store = next(check for check in checks if check.name == INSTANCE_STORE_CHECK)
    if store.status is not RuntimeCheckStatus.OK:
        print(f"instance_store=refused reason={store.reason}")
    return (
        0
        if core.status is RuntimeCheckStatus.OK
        and store.status is RuntimeCheckStatus.OK
        else 1
    )
