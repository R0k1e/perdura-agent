"""Dashboard Plugin administration HTTP surface."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response, UploadFile
from perdura.abi.plugin.catalog import (
    PluginActivationResult,
    PluginDeactivationResult,
)
from perdura.abi.plugin.gateway import IMSetupSessionStartRequest
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    BINARY_RESPONSE_DOCUMENTATION,
    binary_download_documentation,
    sse_response_documentation,
)
from perdura.api.http.streaming import (
    ServerSentEventResponse,
    event_stream_response,
    iter_gateway_session_events,
)
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.plugins import (
    DashboardIMConnectionListResponse,
    DashboardIMPresenceListResponse,
    DashboardIMSetupContractView,
    DashboardIMSetupSessionStatusView,
    DashboardIMTestResultView,
    DashboardPluginCatalogView,
    DashboardPluginConfigView,
    DashboardPluginDependencyView,
    DashboardPluginDetailView,
    DashboardPluginOptionsCatalogView,
    DashboardPluginPortListView,
    IMSetupRequest,
    PluginAdmissionReceipt,
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidatesView,
    PluginExternalContentsView,
    PluginExternalImportRequest,
    PluginExternalImportResponse,
    PluginExternalSource,
    PluginFamilyRemovalResultView,
    PluginRemovalResultView,
    ToolDirectoryCatalogView,
    dashboard_im_setup_contract_view,
)
from pydantic import BaseModel, ConfigDict

from ..deps import ApplicationServicesDep, DashboardMutationContextDep

router = APIRouter(
    prefix="/ui-api/v1/plugins",
    tags=["plugins"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)

PLUGIN_CONTENT_DIGEST_HEADER = "X-Plugin-Content-Digest"
_PLUGIN_PACKAGE_MEDIA_TYPE = "application/zip"
_PLUGIN_PACKAGE_RESPONSE_DOCUMENTATION = binary_download_documentation(
    media_type=_PLUGIN_PACKAGE_MEDIA_TYPE,
    description="Canonical Plugin package archive.",
    headers={
        PLUGIN_CONTENT_DIGEST_HEADER: "sha256 of the canonical package bytes.",
    },
)


class PluginConfigValuesRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    values: dict[str, object]


@router.get("/catalog", response_model=DashboardPluginCatalogView)
async def plugin_catalog(
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardPluginCatalogView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.plugins.dashboard_catalog(
            context,
            services.plugin_library_runtime,
        ),
    )


@router.get("/options", response_model=DashboardPluginOptionsCatalogView)
async def read_plugin_options_catalog(
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardPluginOptionsCatalogView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.plugins.dashboard_options(context)
    )


@router.get("/tools", response_model=ToolDirectoryCatalogView)
async def read_tool_directory(
    request: Request,
    services: ApplicationServicesDep,
) -> ToolDirectoryCatalogView:
    """Return the visible Tool catalog as a deterministic navigation tree."""
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.plugins.dashboard_tool_directory(context)
    )


@router.get(
    "/im/connections",
    response_model=DashboardIMConnectionListResponse,
)
async def read_im_connections(
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardIMConnectionListResponse:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    connections = await invoke_application(
        request,
        services.plugins.dashboard_im_connections(context, services.runtime),
    )
    return DashboardIMConnectionListResponse(root=tuple(connections))


@router.get(
    "/im/presence",
    response_model=DashboardIMPresenceListResponse,
)
async def read_im_presence(
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardIMPresenceListResponse:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    presence = await invoke_application(
        request,
        services.plugins.dashboard_im_presence(context),
    )
    return DashboardIMPresenceListResponse(root=tuple(presence))


@router.post("/{name}/{version}/activate", response_model=PluginActivationResult)
async def activate_plugin(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> PluginActivationResult:
    return await invoke_application(
        request,
        services.plugins.dashboard_activate(
            context,
            services.runtime,
            name=name,
            version=version,
        ),
    )


@router.post("/{name}/deactivate", response_model=PluginDeactivationResult)
async def deactivate_plugin(
    name: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> PluginDeactivationResult:
    return await invoke_application(
        request,
        services.plugins.dashboard_deactivate(
            context,
            services.runtime,
            name=name,
        ),
    )


@router.delete("/{name}/{version}", response_model=PluginRemovalResultView)
async def remove_plugin(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> PluginRemovalResultView:
    return await invoke_application(
        request,
        services.plugins.dashboard_remove(
            context,
            services.plugin_library_runtime,
            name=name,
            version=version,
        ),
    )


@router.delete("/{name}", response_model=PluginFamilyRemovalResultView)
async def remove_plugin_family(
    name: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> PluginFamilyRemovalResultView:
    return await invoke_application(
        request,
        services.plugins.dashboard_remove_family(
            context,
            services.plugin_library_runtime,
            name=name,
        ),
    )


@router.get("/import/candidates", response_model=PluginExternalCandidatesView)
async def discover_external_plugin_candidates(
    request: Request,
    services: ApplicationServicesDep,
    query: Annotated[str | None, Query(min_length=1, max_length=80)] = None,
    source: Annotated[PluginExternalSource | None, Query()] = None,
    kind: Annotated[PluginExternalCandidateKind | None, Query()] = None,
    partial: Annotated[bool, Query()] = False,
) -> PluginExternalCandidatesView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.plugins.dashboard_external_candidates(
            context,
            services.runtime,
            query=query,
            source=source,
            kind=kind,
            partial=partial,
        ),
    )


@router.get("/import/contents", response_model=PluginExternalContentsView)
async def inspect_external_plugin_contents(
    request: Request,
    services: ApplicationServicesDep,
    candidate_id: Annotated[
        PluginExternalCandidateId, Query(min_length=1, max_length=4096)
    ],
) -> PluginExternalContentsView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.plugins.dashboard_inspect_external_plugin(
            context, services.runtime, candidate_id=candidate_id
        ),
    )


@router.post(
    "/import/selected",
    response_model=PluginExternalImportResponse,
)
async def import_external_plugins(
    import_request: PluginExternalImportRequest,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> PluginExternalImportResponse:
    return await invoke_application(
        request,
        services.plugins.dashboard_import_external_plugins(
            context,
            services.runtime,
            candidate_ids=import_request.candidate_ids,
        ),
    )


@router.post("/package", response_model=PluginAdmissionReceipt)
async def admit_plugin_package(
    file: UploadFile,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> PluginAdmissionReceipt:
    """Admit one canonical or supported foreign-layout ZIP package."""

    # No size gate here: the archive authority enforces every byte and member
    # limit before it reads a member, and a second limit could only disagree.
    content = await file.read()
    return await invoke_application(
        request,
        services.plugins.dashboard_admit_package(
            context,
            services.runtime,
            content=content,
        ),
    )


@router.get(
    "/{name}/{version}/package",
    response_class=Response,
    responses=_PLUGIN_PACKAGE_RESPONSE_DOCUMENTATION,
)
async def export_plugin_package(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
) -> Response:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    export = await invoke_application(
        request,
        services.plugins.dashboard_export_package(
            context,
            services.plugin_library_runtime,
            name=name,
            version=version,
        ),
    )
    return Response(
        content=export.content,
        media_type=_PLUGIN_PACKAGE_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{export.filename}"',
            PLUGIN_CONTENT_DIGEST_HEADER: str(export.content_digest),
        },
    )


@router.get("/{name}/{version}/config", response_model=DashboardPluginConfigView)
async def get_plugin_config(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardPluginConfigView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.plugins.dashboard_config(context, services.runtime, name, version),
    )


@router.get("/{name}/ports", response_model=DashboardPluginPortListView)
async def get_plugin_ports(
    name: str,
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardPluginPortListView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.plugins.dashboard_ports(context, name)
    )


@router.get(
    "/{name}/{version}/dependencies", response_model=DashboardPluginDependencyView
)
async def get_plugin_dependencies(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardPluginDependencyView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.plugins.dashboard_plugin_dependencies(
            context, services.runtime, name, version
        ),
    )


@router.post(
    "/{name}/{version}/dependencies/install",
    response_model=DashboardPluginDependencyView,
)
async def install_plugin_dependencies(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardPluginDependencyView:
    return await invoke_application(
        request,
        services.plugins.dashboard_install_dependencies(
            context, services.runtime, name, version
        ),
    )


@router.post(
    "/{name}/{version}/dependencies/cancel",
    response_model=DashboardPluginDependencyView,
)
async def cancel_plugin_dependencies(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardPluginDependencyView:
    return await invoke_application(
        request,
        services.plugins.dashboard_cancel_dependencies(
            context, services.runtime, name, version
        ),
    )


@router.get("/{name}/{version}/detail", response_model=DashboardPluginDetailView)
async def get_plugin_detail(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardPluginDetailView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.plugins.dashboard_plugin_detail(
            context,
            services.runtime,
            name,
            version,
        ),
    )


@router.get(
    "/{name}/{version}/asset",
    response_class=Response,
    responses=BINARY_RESPONSE_DOCUMENTATION,
)
async def get_plugin_asset(
    name: str,
    version: str,
    request: Request,
    services: ApplicationServicesDep,
    path: Annotated[str, Query()],
) -> Response:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    asset = await invoke_application(
        request,
        services.plugins.dashboard_plugin_asset(context, name, version, path),
    )
    return Response(content=asset.content, media_type=asset.media_type)


@router.post("/{name}/{version}/config", response_model=DashboardPluginConfigView)
async def write_plugin_config(
    name: str,
    version: str,
    config_request: PluginConfigValuesRequest,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardPluginConfigView:
    return await invoke_application(
        request,
        services.plugins.dashboard_write_instance_config(
            context,
            services.runtime,
            name,
            version,
            config_request.values,
        ),
    )


@router.get(
    "/{name}/im/contract",
    response_model=DashboardIMSetupContractView,
)
async def get_plugin_im_contract(
    name: str,
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardIMSetupContractView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    contract = await invoke_application(
        request,
        services.plugins.dashboard_im_contract(context, name),
    )
    return dashboard_im_setup_contract_view(contract)


@router.post(
    "/{name}/im/sessions",
    response_model=DashboardIMSetupSessionStatusView,
)
async def start_plugin_im_session(
    name: str,
    payload: IMSetupSessionStartRequest,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardIMSetupSessionStatusView:
    return await invoke_application(
        request,
        services.plugins.dashboard_start_im_session(context, name, payload),
    )


@router.get(
    "/{name}/im/session-events/{session_id:path}",
    response_model=DashboardIMSetupSessionStatusView,
    response_class=ServerSentEventResponse,
    responses=sse_response_documentation("DashboardIMSetupSessionStatusView"),
)
async def plugin_im_session_events(
    name: str,
    session_id: str,
    request: Request,
    services: ApplicationServicesDep,
):
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    events = await invoke_application(
        request,
        services.plugins.dashboard_watch_im_session(context, name, session_id),
    )
    return event_stream_response(iter_gateway_session_events(events))


@router.get(
    "/{name}/im/sessions/{session_id:path}",
    response_model=DashboardIMSetupSessionStatusView,
)
async def plugin_im_session_status(
    name: str,
    session_id: str,
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardIMSetupSessionStatusView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.plugins.dashboard_im_session(context, name, session_id),
    )


@router.post(
    "/{name}/im/sessions/{session_id:path}/refresh",
    response_model=DashboardIMSetupSessionStatusView,
)
async def refresh_plugin_im_session(
    name: str,
    session_id: str,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardIMSetupSessionStatusView:
    return await invoke_application(
        request,
        services.plugins.dashboard_refresh_im_session(context, name, session_id),
    )


@router.post("/{name}/im/test", response_model=DashboardIMTestResultView)
async def plugin_im_test(
    name: str,
    payload: IMSetupRequest,
    request: Request,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardIMTestResultView:
    return await invoke_application(
        request,
        services.plugins.dashboard_test_im(context, name, payload),
    )


__all__ = ["PLUGIN_CONTENT_DIGEST_HEADER", "router"]
