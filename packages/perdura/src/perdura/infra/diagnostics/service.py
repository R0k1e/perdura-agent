"""Health service that turns host state into user-facing diagnostics.

The service owns health profile semantics and report persistence. Documentation
should describe how to run health checks, while this module explains what each
profile actually covers.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from anyio import to_thread
from omegaconf import DictConfig, OmegaConf
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.plugin.provider import (
    ProviderAuthReadiness,
    ProviderCredentialMode,
    ProviderErrorCode,
)
from perdura.abi.plugin.ui import (
    PluginUiRegistration,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.health import (
    DiagnosticCode,
    HealthItem,
    HealthReport,
    dashboard_health_report,
)
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.plugin_host.status import (
    PluginLoadPhase,
    PluginLoadStatus,
    PluginStatus,
)
from perdura.app.runtime_availability import InstanceRootUnavailableError
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelEntryView,
    RuntimeCheckResult,
    RuntimeCheckStatus,
)
from perdura.contracts.dashboard.health import DashboardHealthReportView
from perdura.contracts.dashboard.plugins import IMSetupRequest
from perdura.contracts.dashboard.setup import (
    ProviderTestRequest,
)
from perdura.infra.config.bootstrap_reader import read_merged_final_bootstrap_config
from perdura.infra.config.paths import (
    default_base_config_path,
    instance_health_report_path,
)
from perdura.infra.config.store import ConfigStore
from perdura.infra.process.process_liveness import capture_process_identity
from perdura.infra.runtime.host_restart import (
    HostRestart,
    host_restart_of,
    host_restart_text,
)
from perdura.infra.setup.constants import MODEL_API_KEY
from perdura.infra.setup.playwright_runtime_probe import (
    SubprocessPlaywrightRuntimeProbe,
)
from perdura.infra.setup.runtime_checks import (
    missing_dashboard_assets,
    run_runtime_checks,
    sandbox_check,
)
from perdura.infra.setup.service import SetupService
from perdura.kernel.instance.rows import InstanceRows
from perdura.primitive.health import HealthProfile, HealthStatus
from perdura.primitive.identities import PluginName
from returns.result import Result


class HealthPluginRegistryPort(Protocol):
    def list_plugin_packages(self) -> tuple[PluginPackageRegistration, ...]: ...

    def has_owner(self, owner: str) -> bool: ...

    def list_plugin_ui_contributions(self) -> tuple[PluginUiRegistration, ...]: ...


@dataclass(frozen=True)
class ResolvedModelHealthConfig:
    model_entry: ModelEntryPatch
    registry_name: str
    provider: str
    model_name: str
    api_base: str | None
    api_key: str | None
    api_key_ref: str | None
    auth_mode: ProviderCredentialMode
    requires_api_key: bool
    auth_file: str | None
    auth_state: ModelAuthState
    auth_state_message: str | None


class ModelAuthState(StrEnum):
    READY = "ready"
    MISSING = "missing"
    UNKNOWN = "unknown"


_AUTH_READINESS_TO_STATE: dict[ProviderAuthReadiness, ModelAuthState] = {
    ProviderAuthReadiness.READY: ModelAuthState.READY,
    ProviderAuthReadiness.MISSING: ModelAuthState.MISSING,
    ProviderAuthReadiness.UNKNOWN: ModelAuthState.UNKNOWN,
}

# The provider owns failure classification; this maps its vocabulary onto the
# diagnostic vocabulary. The mapping is total over ProviderErrorCode -- see the
# completeness check below -- so a member added without an entry here fails at
# import instead of silently resolving through a fallback
# (PROVIDER-OVERFLOW-003). The entries below that answer MODEL_TEST_FAILED
# state explicitly what an unlisted-code fallback used to supply silently.
_PROVIDER_ERROR_TO_DIAGNOSTIC_CODE: dict[ProviderErrorCode, DiagnosticCode] = {
    ProviderErrorCode.AUTHENTICATION_FAILED: DiagnosticCode.MODEL_AUTH_FAILED,
    ProviderErrorCode.TIMEOUT: DiagnosticCode.MODEL_NETWORK_FAILED,
    ProviderErrorCode.TRANSPORT_FAILED: DiagnosticCode.MODEL_NETWORK_FAILED,
    ProviderErrorCode.RATE_LIMITED: DiagnosticCode.MODEL_TEST_FAILED,
    ProviderErrorCode.INVALID_RESPONSE: DiagnosticCode.MODEL_TEST_FAILED,
    ProviderErrorCode.EMPTY_COMPLETION: DiagnosticCode.MODEL_TEST_FAILED,
    ProviderErrorCode.INVALID_CONFIGURATION: DiagnosticCode.MODEL_TEST_FAILED,
    ProviderErrorCode.CLIENT_OUTDATED: DiagnosticCode.MODEL_TEST_FAILED,
    ProviderErrorCode.UNAVAILABLE: DiagnosticCode.MODEL_TEST_FAILED,
    ProviderErrorCode.CONTEXT_OVERFLOW: DiagnosticCode.MODEL_TEST_FAILED,
}

_unmapped_provider_error_codes = frozenset(ProviderErrorCode) - frozenset(
    _PROVIDER_ERROR_TO_DIAGNOSTIC_CODE
)
if _unmapped_provider_error_codes:
    raise AssertionError(
        "perdura.infra.diagnostics.service: _PROVIDER_ERROR_TO_DIAGNOSTIC_CODE is not "
        "total over ProviderErrorCode; unmapped="
        f"{sorted(code.value for code in _unmapped_provider_error_codes)!r}"
    )


class HealthService:
    """Compute health reports without leaking unrelated runtime internals."""

    def __init__(
        self,
        *,
        storage: ConfigStore | None = None,
        setup_service: SetupService,
        dashboard_assets_dir: Path,
        unavailable_contexts: Callable[[], tuple[ContextRuntimeUnavailableError, ...]],
        plugin_registry: HealthPluginRegistryPort | None = None,
        runtime_state: Callable[[], InstanceRows] | None = None,
        runtime_fault: Callable[[], BaseException | None] | None = None,
        process_boundary: ResolvedProcessBoundary | None = None,
    ) -> None:
        self._storage = storage or ConfigStore()
        self._setup_service = setup_service
        self._dashboard_assets_dir = dashboard_assets_dir
        self._unavailable_contexts = unavailable_contexts
        self._plugin_registry = plugin_registry
        self._runtime_state = runtime_state
        self._runtime_fault = runtime_fault
        self._process_boundary = process_boundary
        self._created_at = time.time()
        # Stamped before this Host served, so it holds for the Host's lifetime.
        self._restart = host_restart_of(
            self._storage.paths.instance_dir, capture_process_identity(os.getpid())
        )

    def latest(self) -> HealthReport:
        runtime_fault = self._runtime_fault
        fault = runtime_fault() if runtime_fault is not None else None
        if isinstance(fault, InstanceRootUnavailableError):
            return self._report(
                HealthProfile.QUICK,
                [
                    HealthItem(
                        id="runtime.phase",
                        title="Runtime lifecycle",
                        status=HealthStatus.FAILED,
                        code=DiagnosticCode.RUNTIME_UNHEALTHY,
                        message=str(fault),
                        guide="The Host restarts itself to open the Instance directory again.",
                    )
                ],
            )
        report_path = self._report_path()
        report = (
            HealthReport.model_validate_json(report_path.read_text(encoding="utf-8"))
            if report_path.exists()
            else self._report(HealthProfile.QUICK, self._quick_items())
        )
        boundary = self._process_boundary
        has_sandbox = any(item.id == "runtime.sandbox" for item in report.items)
        if boundary is None or (
            has_sandbox
            and report.finished_at is not None
            and report.finished_at >= self._created_at
        ):
            return self._stating_this_host(report)
        items = (
            *(item for item in report.items if item.id != "runtime.sandbox"),
            _runtime_check_item(sandbox_check(boundary)),
        )
        return self._stating_this_host(
            report.model_copy(
                update={"items": items, "status": _aggregate_status(list(items))}
            )
        )

    def _stating_this_host(self, report: HealthReport) -> HealthReport:
        """Add, to this Host's answer only, its last restart and what cannot open.

        A report is persisted without them, so a later Host never reads them back.
        They leave its status: the phone app opens only on `ok`, and one Context
        that cannot open must not close it to the others.
        """

        restart = self._restart
        unavailable = self._unavailable_contexts()
        stated = (
            *(() if restart is None else (_restart_item(restart),)),
            *(() if not unavailable else (_unavailable_contexts_item(unavailable),)),
        )
        return report.model_copy(update={"items": (*report.items, *stated)})

    async def check(self, profile: HealthProfile) -> HealthReport:
        runtime_fault = self._runtime_fault
        if runtime_fault is not None and isinstance(
            runtime_fault(), InstanceRootUnavailableError
        ):
            return self.latest()
        started_at = time.time()
        items = await self._items_for_profile(profile)
        report = HealthReport(
            profile=profile,
            status=_aggregate_status(items),
            items=tuple(items),
            started_at=started_at,
            finished_at=time.time(),
        )
        if runtime_fault is not None and isinstance(
            runtime_fault(), InstanceRootUnavailableError
        ):
            return self.latest()
        self._write_report(report)
        return self._stating_this_host(report)

    async def dashboard_latest(
        self,
        context: BoundaryCallContext,
    ) -> Result[DashboardHealthReportView, BoundaryError]:
        del context

        async def operation() -> DashboardHealthReportView:
            return dashboard_health_report(self.latest())

        return await boundary_result(operation)

    async def dashboard_check(
        self,
        context: BoundaryCallContext,
        profile: HealthProfile,
    ) -> Result[DashboardHealthReportView, BoundaryError]:
        del context

        async def operation() -> DashboardHealthReportView:
            return dashboard_health_report(await self.check(profile))

        return await boundary_result(operation)

    async def _items_for_profile(self, profile: HealthProfile) -> list[HealthItem]:
        # Profiles are additive product contracts. Keep the composition explicit
        # so docs can stay short and callers can reason about what each profile
        # actually runs.
        if profile is HealthProfile.QUICK:
            return self._quick_items()
        if profile is HealthProfile.STARTUP:
            return [*self._quick_items(), *await self._startup_items()]
        if profile is HealthProfile.RUNTIME:
            return [
                *self._quick_items(),
                *await to_thread.run_sync(self._runtime_items),
            ]
        if profile is HealthProfile.MODEL:
            return [*self._quick_items(), await self._model_item(run_test=True)]
        if profile is HealthProfile.PLUGINS:
            return [*self._quick_items(), *self._plugin_items()]
        if profile is HealthProfile.GATEWAYS:
            return [*self._quick_items(), await self._gateway_item(run_test=True)]
        if profile is HealthProfile.FULL:
            return [
                *self._quick_items(),
                *await to_thread.run_sync(self._runtime_items),
                await self._model_item(run_test=True),
                *self._plugin_items(),
                await self._gateway_item(run_test=True),
            ]
        return self._quick_items()

    def _quick_items(self) -> list[HealthItem]:
        # Quick health only checks durable local surfaces and static assets.
        return [
            self._instance_dir_item(),
            self._base_config_item(),
            self._user_config_item(),
            self._dashboard_static_item(),
            self._model_config_item(),
        ]

    def _runtime_items(self) -> list[HealthItem]:
        return [
            _runtime_check_item(check)
            for check in run_runtime_checks(
                self._storage.paths,
                dashboard_assets_dir=self._dashboard_assets_dir,
                playwright_probe=SubprocessPlaywrightRuntimeProbe(),
                in_force_boundary=self._process_boundary,
            )
        ]

    async def _startup_items(self) -> list[HealthItem]:
        runtime_state = self._runtime_state
        if runtime_state is None:
            return [
                HealthItem(
                    id="runtime.phase",
                    title="Runtime lifecycle",
                    status=HealthStatus.FAILED,
                    code=DiagnosticCode.RUNTIME_UNHEALTHY,
                    message="Runtime lifecycle is unavailable.",
                    guide="Start the local Perdura runtime and retry the startup check.",
                ),
            ]
        # Checked before reading `runtime_state()`: a faulted control plane's
        # last committed state reads exactly like a healthy one's, so only a
        # source that actually observes the mailbox's fault flag can tell
        # the two apart. The liveness probe (`/health`) is deliberately not
        # this source -- it must keep reporting ok so an orchestrator does
        # not restart a Host that is still serving its open Contexts.
        runtime_fault = self._runtime_fault
        fault = runtime_fault() if runtime_fault is not None else None
        if fault is not None:
            return [
                HealthItem(
                    id="runtime.phase",
                    title="Runtime lifecycle",
                    status=HealthStatus.FAILED,
                    code=DiagnosticCode.RUNTIME_UNHEALTHY,
                    message=(
                        "The Instance control plane has faulted and is "
                        f"permanently unavailable for this process: "
                        f"{type(fault).__name__}: {fault}"
                    ),
                    guide="The Host restarts itself to recover the control plane.",
                ),
            ]
        runtime_state()
        return [
            HealthItem(
                id="runtime.phase",
                title="Runtime lifecycle",
                status=HealthStatus.OK,
                message="Resident runtime state is available.",
                guide="Runtime startup completed.",
            )
        ]

    async def _model_item(self, *, run_test: bool) -> HealthItem:
        # Model health keeps configuration validation separate from live
        # connectivity so setup can distinguish "missing config" from "provider
        # rejected the request".
        model = self._resolve_model_health_config()
        if model is None:
            return HealthItem(
                id="model.connectivity",
                title="Model connectivity",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.MODEL_CONFIG_MISSING,
                message="No default provider is configured.",
                guide="Configure a default model in Settings.",
            )
        if model.auth_state is ModelAuthState.MISSING:
            return HealthItem(
                id="model.connectivity",
                title="Model connectivity",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.SECRET_MISSING,
                message=model.auth_state_message
                or "The configured model auth artifact is missing.",
                guide="Restore the local subscription login or save the required auth artifact.",
                details={"protocol": model.provider, "model": model.model_name},
            )
        if model.requires_api_key and model.api_key is None:
            return HealthItem(
                id="model.connectivity",
                title="Model connectivity",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.SECRET_MISSING,
                message="The configured model API key is missing.",
                guide="Save the default model API key in Settings.",
                details={"secret": model.api_key_ref or MODEL_API_KEY},
            )
        if not run_test:
            return HealthItem(
                id="model.connectivity",
                title="Model connectivity",
                status=HealthStatus.UNKNOWN,
                message="Model configuration is present but has not been tested.",
                guide="Run the model health check.",
            )
        result = await self._setup_service.test_provider(
            ProviderTestRequest(
                model_entry=model.model_entry.model_copy(
                    update={"api_key": model.api_key}
                ),
                auth_mode=model.auth_mode,
            )
        )
        if result.ok:
            return HealthItem(
                id="model.connectivity",
                title="Model connectivity",
                status=HealthStatus.OK,
                message=result.message,
                details={"protocol": result.protocol, "model": result.model},
            )
        return HealthItem(
            id="model.connectivity",
            title="Model connectivity",
            status=HealthStatus.FAILED,
            code=_diagnostic_code_for(result.error_code),
            message=result.message,
            guide=(
                "Restore the local subscription login, then rerun the model health check."
                if result.credential_mode is ProviderCredentialMode.LOCAL_SUBSCRIPTION
                else "Fix model credentials or network access, then rerun the model health check."
            ),
            details={"protocol": result.protocol, "model": result.model},
        )

    def _plugin_items(self) -> list[HealthItem]:
        registry = self._plugin_registry
        if registry is None:
            return [
                HealthItem(
                    id="plugins.runtime",
                    title="Plugin runtime",
                    status=HealthStatus.UNKNOWN,
                    message="Plugin runtime is not available.",
                    guide="Start the Perdura API server, then rerun plugin health.",
                )
            ]
        packages = registry.list_plugin_packages()
        items: list[HealthItem] = []
        loaded_count = 0
        for package in packages:
            if registry.has_owner(str(package.manifest.name)):
                loaded_count += 1
            elif package.validation_diagnostics:
                items.append(
                    _plugin_failure_item(
                        package.manifest.name,
                        PluginStatus(
                            status=PluginLoadStatus.FAILED,
                            phase=package.validation_diagnostics[-1].phase,
                            diagnostics=package.validation_diagnostics,
                        ),
                    )
                )
        if items:
            return items
        return [
            HealthItem(
                id="plugins.loaded",
                title="Plugins",
                status=HealthStatus.OK,
                message=f"{loaded_count} plugin(s) loaded without reported failures.",
                details={"loaded_count": loaded_count, "package_count": len(packages)},
            )
        ]

    async def _gateway_item(self, *, run_test: bool) -> HealthItem:
        # Gateway health reports the configured durable profile, and tests its
        # connection only when a test is asked for.
        gateway = next(
            (
                profile
                for profile in self._setup_service.im_profiles()
                if profile.enabled
            ),
            None,
        )
        if gateway is None:
            return HealthItem(
                id="gateways.config",
                title="Gateways",
                status=HealthStatus.OK,
                message="No IM gateway is enabled.",
                guide="Configure a gateway only if message ingress is required.",
            )
        if not run_test:
            return HealthItem(
                id="gateways.connection",
                title="Gateway connection",
                status=HealthStatus.UNKNOWN,
                message=f"{gateway.platform}:{gateway.name} is configured but not tested.",
                guide="Run the gateway health check.",
            )
        result = await self._setup_service.test_im(
            IMSetupRequest(
                platform=gateway.platform,
                enabled=gateway.enabled,
                name=gateway.name,
                fields=gateway.fields,
                secret_refs=gateway.secret_refs,
            )
        )
        test_details: JsonObject = {
            "platform": result.platform,
            "name": result.name,
        }
        if result.session_id is not None:
            test_details["session_id"] = result.session_id
        if result.ok:
            return HealthItem(
                id="gateways.connection",
                title="Gateway connection",
                status=HealthStatus.OK,
                message=result.message,
                details=test_details,
            )
        return HealthItem(
            id="gateways.connection",
            title="Gateway connection",
            status=HealthStatus.FAILED,
            code=DiagnosticCode.GATEWAY_CONNECT_FAILED,
            message=result.message,
            guide=result.guide or "Fix gateway credentials and rerun gateway health.",
            details=test_details,
        )

    def _instance_dir_item(self) -> HealthItem:
        path = self._storage.paths.instance_dir
        if path.exists() and path.is_dir():
            return HealthItem(
                id="instance.dir",
                title="Instance directory",
                status=HealthStatus.OK,
                message=f"Instance directory is available at {path}.",
                details={"path": str(path)},
            )
        return HealthItem(
            id="instance.dir",
            title="Instance directory",
            status=HealthStatus.FAILED,
            code=DiagnosticCode.CONFIG_MISSING,
            message=f"Instance directory is missing: {path}.",
            guide="Run the Perdura installer or setup.",
            details={"path": str(path)},
        )

    def _base_config_item(self) -> HealthItem:
        path = default_base_config_path()
        if not path.exists():
            return HealthItem(
                id="default_config.readable",
                title="Default configuration",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.CONFIG_MISSING,
                message=f"Package default config is missing: {path}.",
                guide="Reinstall Perdura from a complete package or source checkout.",
                details={"path": str(path)},
            )
        try:
            raw_config = OmegaConf.load(path)
        except Exception as exc:
            return HealthItem(
                id="default_config.readable",
                title="Default configuration",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.CONFIG_INVALID,
                message=f"Package default config is invalid: {exc}",
                guide="Reinstall Perdura from a complete package or source checkout.",
                details={"path": str(path), "exception_type": type(exc).__name__},
            )
        if not isinstance(raw_config, DictConfig):
            return HealthItem(
                id="default_config.readable",
                title="Default configuration",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.CONFIG_INVALID,
                message=(
                    "Package default config is invalid: expected mapping, "
                    f"got {type(raw_config).__name__}."
                ),
                guide="Reinstall Perdura from a complete package or source checkout.",
                details={"path": str(path), "value_type": type(raw_config).__name__},
            )
        return HealthItem(
            id="default_config.readable",
            title="Default configuration",
            status=HealthStatus.OK,
            message="Package default config is readable.",
            details={"path": str(path)},
        )

    def _user_config_item(self) -> HealthItem:
        """Judge the optional overlay by the rule startup uses.

        The merged configuration is the authority whether or not an overlay
        exists. Health must reject the same missing required fields as startup.
        """

        path = self._storage.paths.config_path
        try:
            read_merged_final_bootstrap_config(
                default_base_config_path(),
                path,
            )
        except Exception as exc:
            return HealthItem(
                id="config.readable",
                title="User configuration",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.CONFIG_INVALID,
                message=f"Local user config file is invalid: {exc}",
                guide=(
                    f"Fix {path}. It accepts only runtime, otel and "
                    "public_base_url; models, secrets, and backend connections "
                    "are runtime state, not file config."
                ),
                details={"path": str(path), "exception_type": type(exc).__name__},
            )
        return HealthItem(
            id="config.readable",
            title="User configuration",
            status=HealthStatus.OK,
            message="Local config overlay is valid.",
            details={"path": str(path)},
        )

    def _registered_plugin_ui_entries(self) -> list[tuple[str, str, bool]]:
        registry = self._plugin_registry
        if registry is None:
            return []
        entries: list[tuple[str, str, bool]] = []
        for registration in registry.list_plugin_ui_contributions():
            plugin_root = registration.plugin_root
            if plugin_root is None:
                continue
            entry_file = plugin_root / registration.view.path
            entries.append(
                (str(registration.plugin_name), entry_file.name, entry_file.exists())
            )
        return entries

    def _dashboard_static_item(self) -> HealthItem:
        missing = missing_dashboard_assets(
            self._dashboard_assets_dir,
            self._registered_plugin_ui_entries(),
        )
        if missing:
            return HealthItem(
                id="dashboard.static",
                title="Dashboard static files",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.DASHBOARD_STATIC_MISSING,
                message=f"Dashboard static files are missing: {', '.join(missing)}.",
                guide="Reinstall Perdura or rebuild dashboard assets from a source checkout.",
                details={
                    "path": str(self._dashboard_assets_dir),
                    "missing": list(missing),
                },
            )
        return HealthItem(
            id="dashboard.static",
            title="Dashboard static files",
            status=HealthStatus.OK,
            message="Dashboard static files are present.",
            details={"path": str(self._dashboard_assets_dir)},
        )

    def _model_config_item(self) -> HealthItem:
        model = self._resolve_model_health_config()
        if model is None:
            return HealthItem(
                id="model.config",
                title="Model configuration",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.MODEL_CONFIG_MISSING,
                message="No model is configured.",
                guide="Choose a default model in Settings.",
            )
        if model.requires_api_key and model.api_key is None:
            return HealthItem(
                id="model.config",
                title="Model configuration",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.SECRET_MISSING,
                message="Model is configured but its API key is missing.",
                guide="Save the default model API key in Settings.",
                details={
                    "protocol": model.provider,
                    "model": model.model_name,
                    "registry_name": model.registry_name,
                    "secret": model.api_key_ref or MODEL_API_KEY,
                },
            )
        if model.auth_state is ModelAuthState.MISSING:
            return HealthItem(
                id="model.config",
                title="Model configuration",
                status=HealthStatus.FAILED,
                code=DiagnosticCode.SECRET_MISSING,
                message=model.auth_state_message
                or "Model is configured but its local subscription auth is unavailable.",
                guide="Restore the local subscription login or save the required auth artifact.",
                details={
                    "protocol": model.provider,
                    "model": model.model_name,
                    "registry_name": model.registry_name,
                },
            )
        if model.auth_state is ModelAuthState.UNKNOWN:
            return HealthItem(
                id="model.config",
                title="Model configuration",
                status=HealthStatus.UNKNOWN,
                message=model.auth_state_message
                or "Model is saved, but local subscription auth will be verified during the model health check.",
                guide="Run the model health check to confirm the local subscription login state.",
                details={
                    "protocol": model.provider,
                    "model": model.model_name,
                    "registry_name": model.registry_name,
                },
            )
        return HealthItem(
            id="model.config",
            title="Model configuration",
            status=HealthStatus.OK,
            message=f"Model {model.model_name} is configured and ready for connectivity test.",
            details={
                "protocol": model.provider,
                "model": model.model_name,
                "registry_name": model.registry_name,
            },
        )

    def _resolve_model_health_config(self) -> ResolvedModelHealthConfig | None:
        model_settings = self._setup_service.read_model_settings()
        default_model_id = model_settings.default_model_id.strip()
        if not default_model_id:
            return None
        model_entry = next(
            (
                model
                for model in model_settings.models
                if model.model_id.strip() == default_model_id
            ),
            None,
        )
        if model_entry is None:
            return None
        provider = model_entry.protocol.strip()
        if not provider:
            return None
        auth_mode, requires_api_key = self._model_auth_capability(
            model_entry,
            self._setup_service.plugin_registry,
        )
        api_key_ref = model_entry.api_key_ref.strip() or None
        api_key = None
        if requires_api_key:
            api_key = self._resolve_secret_value(api_key_ref)
        auth_file = self._string_arg(model_entry.args.get("auth_file"))
        auth_state, auth_state_message = self._resolve_model_auth_state(
            provider=provider,
            auth_mode=auth_mode,
            auth_file=auth_file,
        )
        return ResolvedModelHealthConfig(
            model_entry=ModelEntryPatch.model_validate(
                model_entry.model_dump(mode="python")
            ),
            registry_name=model_entry.model_id,
            provider=provider,
            model_name=model_entry.model_name,
            api_base=model_entry.api_base.strip() or None,
            api_key=api_key,
            api_key_ref=api_key_ref,
            auth_mode=auth_mode,
            requires_api_key=requires_api_key,
            auth_file=auth_file,
            auth_state=auth_state,
            auth_state_message=auth_state_message,
        )

    @staticmethod
    def _model_auth_capability(
        model_entry: ModelEntryView,
        plugin_registry,
    ) -> tuple[ProviderCredentialMode, bool]:
        capability = plugin_registry.resolve_provider_capability(model_entry.protocol)
        if capability is None:
            return (ProviderCredentialMode.API_KEY, True)
        requires_api_key = capability.requires_api_key
        if requires_api_key is None:
            requires_api_key = (
                capability.credential_mode is ProviderCredentialMode.API_KEY
            )
        return (
            ProviderCredentialMode(capability.credential_mode.value),
            requires_api_key,
        )

    def _resolve_secret_value(self, secret_name: str | None) -> str | None:
        return self._setup_service.resolve_secret_value(secret_name)

    def _resolve_model_auth_state(
        self,
        *,
        provider: str,
        auth_mode: ProviderCredentialMode,
        auth_file: str | None,
    ) -> tuple[ModelAuthState, str | None]:
        if auth_mode is ProviderCredentialMode.API_KEY:
            return (ModelAuthState.READY, None)
        capability = self._setup_service.plugin_registry.resolve_provider_capability(
            provider
        )
        resolver = capability.auth_state_resolver if capability is not None else None
        if resolver is not None:
            probe = resolver(auth_file)
            return (_AUTH_READINESS_TO_STATE[probe.readiness], probe.message or None)
        if auth_file is not None:
            return _generic_auth_file_state(auth_file)
        return (
            ModelAuthState.UNKNOWN,
            "Model is saved, but local subscription auth will be verified during the model health check.",
        )

    @staticmethod
    def _string_arg(value: object) -> str | None:
        if isinstance(value, str):
            normalized = value.strip()
            return normalized if normalized else None
        return None

    def _report_path(self) -> Path:
        return instance_health_report_path(self._storage.paths.instance_dir)

    def _write_report(self, report: HealthReport) -> None:
        self._report_path().write_text(
            report.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )

    @staticmethod
    def _report(profile: HealthProfile, items: list[HealthItem]) -> HealthReport:
        now = time.time()
        return HealthReport(
            profile=profile,
            status=_aggregate_status(items),
            items=tuple(items),
            started_at=now,
            finished_at=now,
        )


def _restart_item(restart: HostRestart) -> HealthItem:
    return HealthItem(
        id="runtime.restart",
        title="Host restart",
        status=HealthStatus.OK,
        message=host_restart_text(restart),
        details=restart.model_dump(mode="json", exclude={"restarted_process"}),
    )


def _unavailable_contexts_item(
    unavailable: tuple[ContextRuntimeUnavailableError, ...],
) -> HealthItem:
    failures = {item.failure for item in unavailable if item.failure is not None}
    reasons = sorted(
        {str(item.failure or item.cause or "unavailable") for item in unavailable}
    )
    if failures & {
        ContextOwnerFailure.OPEN_FILES_EXHAUSTED,
        ContextOwnerFailure.MEMORY_EXHAUSTED,
        ContextOwnerFailure.DISK_FULL,
    }:
        guide = "Free the resource; Perdura opens them again by itself."
    elif ContextOwnerFailure.STORE_NOT_OPENED in failures:
        guide = "Perdura tries them again; the Host log has the full error."
    else:
        guide = "Open one to read its cause; the Host log has the full error."
    return HealthItem(
        id="runtime.contexts",
        title="Workspaces and Agents",
        status=HealthStatus.WARNING,
        code=DiagnosticCode.RUNTIME_UNHEALTHY,
        message=(
            f"{len(unavailable)} cannot open: "
            + ", ".join(reason.replace("_", " ") for reason in reasons)
            + "."
        ),
        guide=guide,
        details={
            "context_ids": sorted(str(item.context_id) for item in unavailable),
            "reasons": list(reasons),
        },
    )


def _runtime_check_item(check: RuntimeCheckResult) -> HealthItem:
    if check.status is RuntimeCheckStatus.OK:
        return HealthItem(
            id=f"runtime.{check.name}",
            title=f"Runtime check: {check.name}",
            status=HealthStatus.OK,
            message=check.detail or f"{check.name} is available.",
            details=_runtime_check_details(check),
        )
    if check.status is RuntimeCheckStatus.OPTIONAL_UNAVAILABLE:
        return HealthItem(
            id=f"runtime.{check.name}",
            title=f"Optional capability: {check.name}",
            status=HealthStatus.OK,
            code=DiagnosticCode.OPTIONAL_UNAVAILABLE,
            message=check.reason or f"{check.name} is unavailable.",
            guide=check.fix or "",
            details=_runtime_check_details(check),
        )
    code = check.code or (
        DiagnosticCode.DASHBOARD_STATIC_MISSING
        if check.name == "dashboard-build"
        else DiagnosticCode.DEPENDENCY_MISSING
        if check.status is RuntimeCheckStatus.MISSING
        else DiagnosticCode.RUNTIME_CHECK_FAILED
    )
    return HealthItem(
        id=f"runtime.{check.name}",
        title=f"Runtime check: {check.name}",
        status=HealthStatus.FAILED,
        code=code,
        message=check.reason or check.detail or f"{check.name} check failed.",
        guide=check.fix
        if check.fix is not None
        else "Fix the runtime dependency and rerun health.",
        requires_sudo=check.requires_sudo,
        details=_runtime_check_details(check),
    )


def _runtime_check_details(check: RuntimeCheckResult) -> JsonObject:
    details: JsonObject = {"status": check.status.value}
    details["requires_sudo"] = check.requires_sudo
    if check.detail is not None:
        details["detail"] = check.detail
    if check.reason is not None:
        details["reason"] = check.reason
    if check.fix is not None:
        details["fix"] = check.fix
    return details


def _diagnostic_code_for(error_code: ProviderErrorCode | None) -> DiagnosticCode:
    # None is not a ProviderErrorCode member: ProviderTestResponse.error_code is
    # None whenever the smoke test failed without a ProviderError at all
    # (provider_testing.py), so that case keeps its own explicit branch here
    # rather than being folded into the table below.
    if error_code is None:
        return DiagnosticCode.MODEL_TEST_FAILED
    return _PROVIDER_ERROR_TO_DIAGNOSTIC_CODE[error_code]


def _generic_auth_file_state(auth_file: str) -> tuple[ModelAuthState, str | None]:
    auth_path = Path(auth_file).expanduser()
    if auth_path.exists():
        return (ModelAuthState.READY, None)
    return (
        ModelAuthState.MISSING,
        f"Required auth file was not found: path={auth_path}.",
    )


def _plugin_failure_item(name: PluginName, status: PluginStatus) -> HealthItem:
    code = (
        DiagnosticCode.PLUGIN_SHUTDOWN_FAILED
        if status.phase is PluginLoadPhase.SHUTDOWN
        else DiagnosticCode.PLUGIN_LOAD_FAILED
    )
    diagnostics: list[JsonValue] = [
        diagnostic.message for diagnostic in status.diagnostics
    ]
    return HealthItem(
        id=f"plugins.{name}",
        title=f"Plugin: {name}",
        status=HealthStatus.FAILED,
        code=code,
        message=status.error or f"Plugin {name!r} is not loaded.",
        guide="Open Plugins, fix configuration or dependencies, then restart the Backend.",
        details={
            "phase": status.phase.value,
            "status": status.status.value,
            "diagnostics": diagnostics,
        },
    )


def _aggregate_status(items: list[HealthItem] | tuple[HealthItem, ...]) -> HealthStatus:
    statuses = {item.status for item in items}
    if HealthStatus.FAILED in statuses:
        return HealthStatus.FAILED
    if HealthStatus.WARNING in statuses:
        return HealthStatus.WARNING
    if HealthStatus.UNKNOWN in statuses:
        return HealthStatus.UNKNOWN
    return HealthStatus.OK


__all__ = ["HealthPluginRegistryPort", "HealthService"]
