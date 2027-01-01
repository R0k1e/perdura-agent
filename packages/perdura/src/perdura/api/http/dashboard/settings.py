"""Dashboard settings transport."""

from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.config.scoped_settings import ScopedSettingsPatch
from perdura.contracts.config.sections.secrets import SecretLocatorView
from perdura.contracts.dashboard.scopes import (
    DashboardScopedSettingsDocumentView,
)
from perdura.contracts.dashboard.settings import ProviderOptionsCatalogView
from perdura.contracts.dashboard.task_permissions import (
    DashboardContextTaskPermissions,
    DashboardTaskPermissionItem,
    DashboardTaskPermissionsView,
    DashboardTaskPermissionUnavailableContext,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

router = APIRouter(
    prefix="/ui-api/v1/settings",
    tags=["settings"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


class SecretDecisionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: SecretLocalDecision
    value: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_value(self) -> SecretDecisionRequest:
        if self.decision is SecretLocalDecision.BIND and self.value is None:
            raise ValueError("secret bind decision requires a non-empty value")
        if self.decision is not SecretLocalDecision.BIND and self.value is not None:
            raise ValueError(
                "secret disable/inherit decisions must not carry a plaintext value"
            )
        return self


@router.get("/options", response_model=ProviderOptionsCatalogView)
async def settings_options_catalog_endpoint(
    request: Request,
    services: ApplicationServicesDep,
) -> ProviderOptionsCatalogView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.settings.dashboard_options(context)
    )


@router.get("/instance", response_model=DashboardScopedSettingsDocumentView)
async def read_instance_scoped_settings_endpoint(
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardScopedSettingsDocumentView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.settings.dashboard_read_instance(context, services.runtime),
    )


@router.patch("/instance", response_model=DashboardScopedSettingsDocumentView)
async def patch_instance_scoped_settings_endpoint(
    request: Request,
    patch: ScopedSettingsPatch,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardScopedSettingsDocumentView:
    document = await invoke_application(
        request,
        services.settings.dashboard_patch_instance(context, services.runtime, patch),
    )
    # The backend section derives the default model's account usage from these
    # settings, so every open view of it reads again.
    services.channels.invalidate_backend()
    return document


@router.get(
    "/instance/task-permissions",
    response_model=DashboardTaskPermissionsView,
    operation_id="dashboard.list_task_permissions",
)
async def list_task_permissions_endpoint(
    request: Request,
    services: ApplicationServicesDep,
) -> DashboardTaskPermissionsView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    listing = await invoke_application(
        request,
        services.context_settings.list_task_permissions(context),
    )
    return DashboardTaskPermissionsView(
        contexts=tuple(
            DashboardContextTaskPermissions(
                context_id=group.context_id,
                display_name=group.display_name,
                layer=group.layer,
                parent_context_id=group.parent_context_id,
                workspace_context_id=group.workspace_context_id,
                entries=tuple(
                    DashboardTaskPermissionItem(
                        entry=item.entry, granted_at=item.granted_at
                    )
                    for item in group.entries
                ),
            )
            for group in listing.contexts
        ),
        unavailable=tuple(
            DashboardTaskPermissionUnavailableContext(
                context_id=item.context_id,
                title=item.title,
                opening=item.opening,
                unavailable_context_id=item.unavailable_context_id,
                cause=item.cause,
                failure=item.failure,
                plugins=item.plugins,
            )
            for item in listing.unavailable
        ),
    )


@router.patch("/instance/secrets/{key}", response_model=SecretLocatorView | None)
async def decide_instance_secret_endpoint(
    request: Request,
    key: str,
    decision: SecretDecisionRequest,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> SecretLocatorView | None:
    if decision.decision is SecretLocalDecision.BIND:
        if decision.value is None:
            raise ValueError("validated bind decision is missing its value")
        locator = await invoke_application(
            request,
            services.settings.dashboard_write_instance_secret(
                context, services.runtime, key, decision.value
            ),
        )
        # The default model's account usage can read its API key.
        services.channels.invalidate_backend()
        return locator
    if decision.decision is SecretLocalDecision.DISABLE:
        raise ValueError("instance secret settings do not support disablement")
    await invoke_application(
        request,
        services.settings.dashboard_remove_instance_secret(
            context, services.runtime, key
        ),
    )
    services.channels.invalidate_backend()
    return None
