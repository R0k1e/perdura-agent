"""The compositions CLI commands run, named by reference.

A command module imports these names, never the composition modules
themselves; `perdura.cli.composition.resolution` imports a reference's module
the first time the command runs.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from perdura.cli.context import (
    ApiTokenOperation,
    AttachToRunningHost,
    BooleanOptionOperation,
    CliCompositionReference,
    DiagnoseOperation,
    ExitCodeOperation,
    OpenRunningDashboard,
    PluginDependencyOperation,
    ProductUpdateSummaryOperation,
    RunApplicationHost,
    StartApplicationHost,
    StatusOperation,
    TextOperation,
    TrajectoryExportOperation,
    UninstallOperation,
)

if TYPE_CHECKING:
    from perdura.abi.json import JsonObject, JsonValue
    from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
    from perdura.app.diagnostics_queries import DiagnosticsApplicationService
    from perdura.primitive.identities import ContextId, InferenceAddress


class RecordedDiagnosticServices(Protocol):
    @property
    def diagnostics(self) -> DiagnosticsApplicationService: ...


@runtime_checkable
class OpenRecordedDiagnostics(Protocol):
    def __call__(
        self, store_root: Path
    ) -> AbstractAsyncContextManager[RecordedDiagnosticServices]: ...


@runtime_checkable
class ReadFromRunningHost(Protocol):
    def __call__(
        self, store_root: Path, path: str, params: Mapping[str, str | float]
    ) -> JsonValue | None: ...


@runtime_checkable
class ReadRecordedDiagnosticRecords(Protocol):
    def __call__(
        self,
        store_root: Path,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        code_run_id: str | None,
        since: float | None,
        limit: int,
    ) -> tuple[RuntimeDiagnosticRecord, ...]: ...


@runtime_checkable
class ReadRuntimeReport(Protocol):
    async def __call__(
        self,
        store_root: Path,
        report: str,
        *,
        context_id: ContextId | None,
        since: float | None,
        limit: int,
    ) -> JsonObject: ...


API_TOKEN_PATH = CliCompositionReference(
    module="perdura.cli.composition.api_token",
    attribute="ensure_api_token_path",
    interface=ApiTokenOperation,
)
API_TOKEN_ROTATE = CliCompositionReference(
    module="perdura.cli.composition.api_token",
    attribute="rotate_api_token",
    interface=ApiTokenOperation,
)

PLUGIN_DEPS_INSTALL = CliCompositionReference(
    module="perdura.cli.composition.plugin_dependencies",
    attribute="install_plugin_dependencies",
    interface=PluginDependencyOperation,
)
PLUGIN_DEPS_STATUS = CliCompositionReference(
    module="perdura.cli.composition.plugin_dependencies",
    attribute="plugin_dependencies_status",
    interface=PluginDependencyOperation,
)
START_APPLICATION_HOST = CliCompositionReference(
    module="perdura.cli.composition.startup",
    attribute="start_cli_application_host",
    interface=StartApplicationHost,
)
STOP_APPLICATION_HOST = CliCompositionReference(
    module="perdura.cli.composition.stop",
    attribute="stop_selected_host",
    interface=ExitCodeOperation,
)
RUN_APPLICATION_HOST = CliCompositionReference(
    module="perdura.cli.composition.serve_host",
    attribute="run_application_host",
    interface=RunApplicationHost,
)
OPEN_RECORDED_DIAGNOSTICS = CliCompositionReference(
    module="perdura.cli.composition.observe",
    attribute="open_recorded_diagnostics",
    interface=OpenRecordedDiagnostics,
)
READ_FROM_RUNNING_HOST = CliCompositionReference(
    module="perdura.cli.composition.observe",
    attribute="read_from_running_host",
    interface=ReadFromRunningHost,
)
READ_RECORDED_DIAGNOSTIC_RECORDS = CliCompositionReference(
    module="perdura.cli.composition.observe",
    attribute="read_recorded_diagnostic_records",
    interface=ReadRecordedDiagnosticRecords,
)
READ_RUNTIME_REPORT = CliCompositionReference(
    module="perdura.cli.composition.observe_runtime",
    attribute="read_runtime_report",
    interface=ReadRuntimeReport,
)
ATTACH_TO_RUNNING_HOST = CliCompositionReference(
    module="perdura.cli.composition.startup",
    attribute="attach_to_running_host",
    interface=AttachToRunningHost,
)
OPEN_RUNNING_DASHBOARD = CliCompositionReference(
    module="perdura.cli.composition.startup",
    attribute="open_running_dashboard",
    interface=OpenRunningDashboard,
)
DIAGNOSE = CliCompositionReference(
    module="perdura.cli.composition.diagnostic",
    attribute="diagnose_selected",
    interface=DiagnoseOperation,
)
TRAJECTORY_EXPORT = CliCompositionReference(
    module="perdura.cli.composition.trajectory",
    attribute="trajectory_export_selected",
    interface=TrajectoryExportOperation,
)
RUN_STATUS = CliCompositionReference(
    module="perdura.cli.composition.status",
    attribute="run_status",
    interface=StatusOperation,
)
READ_INSTANCE_SETTINGS = CliCompositionReference(
    module="perdura.cli.composition.settings",
    attribute="read_instance_settings",
    interface=ExitCodeOperation,
)
CLI_VERSION = CliCompositionReference(
    module="perdura.cli.composition.status",
    attribute="resolve_cli_version",
    interface=TextOperation,
)
REMOTE_ACCESS_STATUS = CliCompositionReference(
    module="perdura.cli.composition.remote_access",
    attribute="print_remote_access_status",
    interface=ExitCodeOperation,
)
REMOTE_ACCESS_DAEMON = CliCompositionReference(
    module="perdura.cli.composition.remote_access",
    attribute="start_remote_access_daemon",
    interface=BooleanOptionOperation,
)
REMOTE_ACCESS_SETUP = CliCompositionReference(
    module="perdura.cli.composition.remote_access",
    attribute="setup_remote_access",
    interface=BooleanOptionOperation,
)
REMOTE_ACCESS_LOGIN = CliCompositionReference(
    module="perdura.cli.composition.remote_access",
    attribute="login_remote_access",
    interface=BooleanOptionOperation,
)
UNINSTALL = CliCompositionReference(
    module="perdura.cli.composition.uninstall",
    attribute="uninstall_selected",
    interface=UninstallOperation,
)


@runtime_checkable
class DashboardInstallationCheck(Protocol):
    def __call__(self) -> str | None: ...


DASHBOARD_INSTALLATION_CHECK = CliCompositionReference(
    module="perdura.cli.composition.update",
    attribute="installed_dashboard_issue",
    interface=DashboardInstallationCheck,
)
UPDATE_SUMMARY = CliCompositionReference(
    module="perdura.cli.composition.update",
    attribute="build_cli_product_update_summary",
    interface=ProductUpdateSummaryOperation,
)

__all__ = [
    "API_TOKEN_PATH",
    "API_TOKEN_ROTATE",
    "ATTACH_TO_RUNNING_HOST",
    "CLI_VERSION",
    "DASHBOARD_INSTALLATION_CHECK",
    "DIAGNOSE",
    "OPEN_RECORDED_DIAGNOSTICS",
    "OPEN_RUNNING_DASHBOARD",
    "PLUGIN_DEPS_INSTALL",
    "PLUGIN_DEPS_STATUS",
    "READ_FROM_RUNNING_HOST",
    "READ_INSTANCE_SETTINGS",
    "READ_RECORDED_DIAGNOSTIC_RECORDS",
    "READ_RUNTIME_REPORT",
    "REMOTE_ACCESS_DAEMON",
    "REMOTE_ACCESS_LOGIN",
    "REMOTE_ACCESS_SETUP",
    "REMOTE_ACCESS_STATUS",
    "RUN_APPLICATION_HOST",
    "RUN_STATUS",
    "START_APPLICATION_HOST",
    "STOP_APPLICATION_HOST",
    "TRAJECTORY_EXPORT",
    "UNINSTALL",
    "UPDATE_SUMMARY",
]
