"""Plugin service application authority."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from perdura.abi.plugin.catalog import (
    PluginActivationResult,
    PluginDeactivationResult,
)
from perdura.abi.plugin.gateway import IMSetupContract, IMSetupSessionStartRequest
from perdura.app.application_boundary import (
    BoundaryAuthorization,
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
)
from perdura.app.plugin.catalog import PluginCatalogRuntime, PluginLibraryRuntime
from perdura.contracts.dashboard.plugins import (
    DashboardIMConnectionView,
    DashboardIMPresenceView,
    DashboardIMSetupSessionStatusView,
    DashboardIMTestResultView,
    DashboardPluginCatalogView,
    DashboardPluginConfigView,
    DashboardPluginDependencyView,
    DashboardPluginDetailView,
    DashboardPluginOptionsCatalogView,
    DashboardPluginPackageExport,
    DashboardPluginPortListView,
    IMSetupRequest,
    PluginAdmissionReceipt,
    PluginAssetContent,
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidatesView,
    PluginExternalContentsView,
    PluginExternalImportResponse,
    PluginExternalSource,
    PluginFamilyRemovalResultView,
    PluginRemovalResultView,
    ToolDirectoryCatalogView,
)
from perdura.primitive.identities import CapabilityToken
from returns.result import Result


class PluginApplicationService(Protocol):
    async def authenticate_bridge_asset(
        self,
        *,
        plugin_name: str,
        asset_token: CapabilityToken,
    ) -> Result[BoundaryAuthorization, BoundaryError]: ...

    async def dashboard_catalog(
        self,
        context: BoundaryCallContext,
        runtime: PluginLibraryRuntime,
    ) -> Result[DashboardPluginCatalogView, BoundaryError]: ...

    async def dashboard_options(
        self, context: BoundaryCallContext
    ) -> Result[DashboardPluginOptionsCatalogView, BoundaryError]: ...

    async def dashboard_tool_directory(
        self, context: BoundaryCallContext
    ) -> Result[ToolDirectoryCatalogView, BoundaryError]: ...

    async def dashboard_im_connections(
        self, context: BoundaryCallContext, runtime: PluginCatalogRuntime
    ) -> Result[tuple[DashboardIMConnectionView, ...], BoundaryError]: ...

    async def dashboard_im_presence(
        self, context: BoundaryCallContext
    ) -> Result[tuple[DashboardIMPresenceView, ...], BoundaryError]: ...

    async def dashboard_activate(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        name: str,
        version: str,
    ) -> Result[PluginActivationResult, BoundaryError]: ...

    async def dashboard_deactivate(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        name: str,
    ) -> Result[PluginDeactivationResult, BoundaryError]: ...

    async def dashboard_remove(
        self,
        context: MutationCallContext,
        runtime: PluginLibraryRuntime,
        *,
        name: str,
        version: str,
    ) -> Result[PluginRemovalResultView, BoundaryError]: ...

    async def dashboard_remove_family(
        self,
        context: MutationCallContext,
        runtime: PluginLibraryRuntime,
        *,
        name: str,
    ) -> Result[PluginFamilyRemovalResultView, BoundaryError]: ...

    async def dashboard_export_package(
        self,
        context: BoundaryCallContext,
        runtime: PluginLibraryRuntime,
        *,
        name: str,
        version: str,
    ) -> Result[DashboardPluginPackageExport, BoundaryError]: ...

    async def dashboard_admit_package(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        content: bytes,
    ) -> Result[PluginAdmissionReceipt, BoundaryError]: ...

    async def dashboard_external_candidates(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        *,
        query: str | None = None,
        source: PluginExternalSource | None = None,
        kind: PluginExternalCandidateKind | None = None,
        partial: bool = False,
    ) -> Result[PluginExternalCandidatesView, BoundaryError]: ...

    async def dashboard_inspect_external_plugin(
        self,
        context: BoundaryCallContext,
        *,
        candidate_id: PluginExternalCandidateId,
    ) -> Result[PluginExternalContentsView, BoundaryError]: ...

    async def dashboard_import_external_plugins(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        candidate_ids: tuple[PluginExternalCandidateId, ...],
    ) -> Result[PluginExternalImportResponse, BoundaryError]: ...

    async def dashboard_config(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
    ) -> Result[DashboardPluginConfigView, BoundaryError]: ...

    async def dashboard_ports(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
    ) -> Result[DashboardPluginPortListView, BoundaryError]: ...

    async def dashboard_plugin_detail(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        name: str,
        version: str,
    ) -> Result[DashboardPluginDetailView, BoundaryError]: ...

    async def dashboard_plugin_dependencies(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        name: str,
        version: str,
    ) -> Result[DashboardPluginDependencyView, BoundaryError]: ...

    async def dashboard_install_dependencies(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        name: str,
        version: str,
    ) -> Result[DashboardPluginDependencyView, BoundaryError]: ...

    async def dashboard_plugin_asset(
        self,
        context: BoundaryCallContext,
        name: str,
        version: str,
        path: str,
    ) -> Result[PluginAssetContent, BoundaryError]: ...

    async def dashboard_write_instance_config(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
        values: dict[str, object],
    ) -> Result[DashboardPluginConfigView, BoundaryError]: ...

    async def dashboard_im_contract(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
    ) -> Result[IMSetupContract, BoundaryError]: ...

    async def dashboard_start_im_session(
        self,
        context: MutationCallContext,
        plugin_name: str,
        request: IMSetupSessionStartRequest,
    ) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]: ...

    async def dashboard_im_session(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
        session_id: str,
    ) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]: ...

    async def dashboard_refresh_im_session(
        self,
        context: MutationCallContext,
        plugin_name: str,
        session_id: str,
    ) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]: ...

    async def dashboard_watch_im_session(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
        session_id: str,
    ) -> Result[AsyncIterator[DashboardIMSetupSessionStatusView], BoundaryError]: ...

    async def dashboard_test_im(
        self,
        context: MutationCallContext,
        plugin_name: str,
        request: IMSetupRequest,
    ) -> Result[DashboardIMTestResultView, BoundaryError]: ...

    async def bridge_asset(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
        asset_token: CapabilityToken,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]: ...
