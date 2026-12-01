"""Dashboard backend connection transport."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.dashboard.authentication import dashboard_cookie_name
from perdura.api.http.deps import (
    NO_CACHE,
    ApplicationServicesDep,
    LocalRemoteAccessMutationContextDep,
    get_server_state,
)
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.backend import (
    BackendAccessView,
    BackendSectionView,
    DashboardDeviceRenameRequest,
    DashboardPendingDeviceView,
)
from perdura.contracts.update_surface import ProductSurfaceKind

router = APIRouter(
    prefix="/ui-api/v1/backend",
    tags=["backend"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


def _dashboard_urls(request: Request) -> tuple[str, str]:
    dashboard_url = get_server_state(request).dashboard_url or str(
        request.url_for("dashboard_root_ui")
    )
    port_suffix = f":{request.url.port}" if request.url.port is not None else ""
    local_url = f"http://127.0.0.1{port_suffix}/dashboard/ui"
    return dashboard_url, local_url


def _on_loopback(request: Request) -> bool:
    return getattr(request.state, "transport_kind", None) == "loopback"


@router.get(
    "/pairing",
    response_model=tuple[DashboardPendingDeviceView, ...],
    operation_id="backend.pendingPairing",
)
async def pending_backend_pairing(
    request: Request, response: Response, services: ApplicationServicesDep
) -> tuple[DashboardPendingDeviceView, ...]:
    response.headers.update(NO_CACHE)
    return await invoke_application(
        request,
        services.backend.dashboard_pending_pairing(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            on_loopback=_on_loopback(request),
        ),
    )


@router.get("/section", response_model=BackendSectionView)
async def read_backend_section_endpoint(
    request: Request,
    surface_kind: ProductSurfaceKind,
    services: ApplicationServicesDep,
) -> BackendSectionView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    _dashboard_url, local_url = _dashboard_urls(request)
    return await invoke_application(
        request,
        services.backend.dashboard_section(
            context,
            local_url=local_url,
            surface_kind=surface_kind,
            on_loopback=_on_loopback(request),
            dashboard_session=request.cookies.get(dashboard_cookie_name(request)),
        ),
    )


@router.post("/remote-access/setup", response_model=BackendAccessView)
async def setup_backend_remote_access_endpoint(
    request: Request,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> BackendAccessView:
    _dashboard_url, local_url = _dashboard_urls(request)
    return await invoke_application(
        request,
        services.backend.dashboard_setup_remote_access(
            context,
            local_url=local_url,
        ),
    )


@router.post("/remote-access/login", response_model=BackendAccessView)
async def login_backend_remote_access_endpoint(
    request: Request,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> BackendAccessView:
    _dashboard_url, local_url = _dashboard_urls(request)
    return await invoke_application(
        request,
        services.backend.dashboard_start_login(
            context,
            local_url=local_url,
        ),
    )


@router.post("/remote-access/enable", response_model=BackendAccessView)
async def enable_backend_remote_access_endpoint(
    request: Request,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> BackendAccessView:
    _dashboard_url, local_url = _dashboard_urls(request)
    return await invoke_application(
        request,
        services.backend.dashboard_enable_remote_access(
            context,
            local_url=local_url,
        ),
    )


@router.post("/remote-access/disable", response_model=BackendAccessView)
async def disable_backend_remote_access_endpoint(
    request: Request,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> BackendAccessView:
    _dashboard_url, local_url = _dashboard_urls(request)
    return await invoke_application(
        request,
        services.backend.dashboard_disable_remote_access(
            context,
            local_url=local_url,
        ),
    )


@router.post("/pairing/{pairing_id}/allow", status_code=204)
async def allow_backend_pairing_endpoint(
    request: Request,
    pairing_id: str,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> Response:
    await invoke_application(
        request,
        services.backend.dashboard_allow_pairing(
            context,
            pairing_id=pairing_id,
        ),
    )
    services.channels.invalidate_backend()
    return Response(status_code=204, headers=NO_CACHE)


@router.post("/pairing/{pairing_id}/deny", status_code=204)
async def deny_backend_pairing_endpoint(
    request: Request,
    pairing_id: str,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> Response:
    await invoke_application(
        request,
        services.backend.dashboard_deny_pairing(
            context,
            pairing_id=pairing_id,
        ),
    )
    services.channels.invalidate_backend()
    return Response(status_code=204, headers=NO_CACHE)


@router.post("/devices/{device_id}/revoke", response_model=BackendAccessView)
async def revoke_backend_device_endpoint(
    request: Request,
    device_id: str,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> BackendAccessView:
    _dashboard_url, local_url = _dashboard_urls(request)
    access = await invoke_application(
        request,
        services.backend.dashboard_revoke_device(
            context,
            local_url=local_url,
            device_id=device_id,
        ),
    )
    services.channels.invalidate_backend()
    return access


@router.post("/devices/{device_id}/rename", response_model=BackendAccessView)
async def rename_backend_device_endpoint(
    request: Request,
    device_id: str,
    body: DashboardDeviceRenameRequest,
    services: ApplicationServicesDep,
    context: LocalRemoteAccessMutationContextDep,
) -> BackendAccessView:
    _dashboard_url, local_url = _dashboard_urls(request)
    access = await invoke_application(
        request,
        services.backend.dashboard_rename_device(
            context,
            local_url=local_url,
            device_id=device_id,
            label=body.label,
        ),
    )
    services.channels.invalidate_backend()
    return access
