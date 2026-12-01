"""Concrete runtime query adapter for local dashboard read models."""

from __future__ import annotations

from dataclasses import dataclass, field

from anyio import to_thread
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result,
)
from perdura.app.backend_dashboard import (
    BackendApplicationService,
    BackendServerState,
    build_backend_surface_service,
)
from perdura.app.config.service import ConfigService
from perdura.app.runtime_queries import RuntimeQueries
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardModelPriceView,
    DashboardProviderModelOptionView,
    DashboardProviderModelsView,
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
    DashboardSandboxState,
    DashboardSandboxView,
)
from perdura.infra.runtime.config.account_usage import AccountUsageGovernor
from perdura.infra.runtime.config.account_usage_read_model import read_account_usage
from perdura.infra.runtime.config.model_price import read_model_price_off_loop
from perdura.infra.runtime.config.provider_models import list_provider_models
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.setup.runtime_checks import (
    PREPARE_SYSTEM_COMMAND,
    sandbox_check,
    sandbox_summary,
)
from perdura.infra.transport.remote_access.access import (
    ensure_remote_access_daemon,
    remote_access_client_installed,
)
from returns.result import Result


@dataclass(frozen=True)
class LocalRuntimeQueryAdapter(RuntimeQueries):
    config: ConfigService
    runtime: InstanceLifecycle
    settings: SettingsUseCases
    process_boundary: ResolvedProcessBoundary
    usage_governor: AccountUsageGovernor = field(default_factory=AccountUsageGovernor)

    async def dashboard_provider_models(
        self,
        context: BoundaryCallContext,
        provider: str,
        auth_file: str | None = None,
    ) -> Result[DashboardProviderModelsView, BoundaryError]:
        del context

        async def operation() -> DashboardProviderModelsView:
            result = await list_provider_models(
                provider,
                auth_file=auth_file,
                resolve_capability=(
                    self.config.require_plugin_registry().resolve_provider_capability
                ),
            )
            capability = (
                self.config.require_plugin_registry().resolve_provider_capability(
                    provider.strip().lower()
                )
            )
            auth_status = (
                await to_thread.run_sync(capability.auth_status_provider)
                if capability is not None
                and capability.auth_status_provider is not None
                else None
            )
            return DashboardProviderModelsView(
                provider=provider,
                models=tuple(
                    DashboardProviderModelOptionView(
                        model_name=option.model_name,
                        display_name=option.display_name,
                        supported_efforts=option.supported_efforts,
                    )
                    for option in result.models
                ),
                source=result.source,
                error=result.error,
                error_code=result.error_code,
                default_auth_source=(
                    auth_status.auth_source if auth_status is not None else None
                ),
                default_auth_path=(
                    auth_status.auth_file_path if auth_status is not None else None
                ),
            )

        return await boundary_result(operation)

    async def dashboard_model_price(
        self, context: BoundaryCallContext, provider: str, model_name: str
    ) -> Result[DashboardModelPriceView, BoundaryError]:
        del context

        async def operation() -> DashboardModelPriceView:
            price = await read_model_price_off_loop(
                provider,
                model_name,
                resolve_capability=(
                    self.config.require_plugin_registry().resolve_provider_capability
                ),
            )
            return DashboardModelPriceView(
                provider=provider, model_name=model_name, price=price
            )

        return await boundary_result(operation)

    async def account_usage(self) -> DashboardRuntimeAccountUsageView:
        view = await read_account_usage(
            self.config, self.runtime, self.settings, governor=self.usage_governor
        )
        return DashboardRuntimeAccountUsageView(
            model_name=view.model_name,
            provider=view.provider,
            supported=view.supported,
            access_mode=view.access_mode,
            access_ready=view.access_ready,
            title=view.title,
            plan=view.plan,
            lines=view.lines,
            windows=view.windows,
            error=view.error,
            error_code=view.error_code,
            fetched_at=view.fetched_at,
        )

    def diagnostics(self) -> DashboardRuntimeDiagnosticsView:
        return DashboardRuntimeDiagnosticsView(
            messages=self.config.read_diagnostics(),
            sandbox=sandbox_view(self.process_boundary),
        )


def sandbox_view(boundary: ResolvedProcessBoundary) -> DashboardSandboxView:
    """What the Host's in-force boundary means for its Tasks, and the fix."""
    check = sandbox_check(boundary)
    summary = sandbox_summary(boundary, check)
    repaired_by_preparation = check.fix == PREPARE_SYSTEM_COMMAND
    return DashboardSandboxView(
        state=DashboardSandboxState(summary["state"]),
        command=PREPARE_SYSTEM_COMMAND if repaired_by_preparation else None,
        requires_sudo=repaired_by_preparation,
    )


def build_local_backend_application_service(
    *,
    config: ConfigService,
    runtime: InstanceLifecycle,
    settings: SettingsUseCases,
    server_state: BackendServerState,
    process_boundary: ResolvedProcessBoundary,
) -> BackendApplicationService:
    queries = LocalRuntimeQueryAdapter(
        config=config,
        runtime=runtime,
        settings=settings,
        process_boundary=process_boundary,
    )

    async def setup_remote_access() -> None:
        await ensure_remote_access_daemon(no_sudo=True)

    return build_backend_surface_service(
        server_state=server_state,
        client_installed_reader=remote_access_client_installed,
        setup_remote_access_action=setup_remote_access,
        diagnostics_reader=queries.diagnostics,
        account_usage_reader=queries.account_usage,
    )


__all__ = ["LocalRuntimeQueryAdapter", "build_local_backend_application_service"]
