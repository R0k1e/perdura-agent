"""The compositions CLI commands run, named by reference.

A command module imports these names, never the composition modules
themselves; `perdura.cli.composition.resolution` imports a reference's module
the first time the command runs.
"""

from __future__ import annotations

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
    from perdura.app.diagnostics_queries import DiagnosticsApplicationService


class RecordedDiagnosticServices(Protocol):
    @property
    def diagnostics(self) -> DiagnosticsApplicationService: ...


@runtime_checkable
class OpenRecordedDiagnostics(Protocol):
    def __call__(
        self, store_root: Path
    ) -> AbstractAsyncContextManager[RecordedDiagnosticServices]: ...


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
    "READ_INSTANCE_SETTINGS",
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
