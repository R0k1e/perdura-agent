"""Project Context applications from the loaded, exactly pinned Plugin catalog."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote, urlencode

from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import PluginPortBinding
from perdura.abi.plugin.ui import PluginUiRegistration, plugin_display_name
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.contracts.dashboard.contexts import DashboardContextApplicationView
from perdura.contracts.dashboard.descriptors import DashboardBridgeSpecView
from perdura.kernel.context.resolution import (
    BuiltContext,
    ResolvedContext,
    ResolvedPlugin,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ContextId,
    DashboardDescriptorId,
    InferenceAddress,
    PluginName,
)


class ContextApplicationRegistry(Protocol):
    def list_plugin_ui_contributions(self) -> tuple[PluginUiRegistration, ...]: ...

    def plugin_package(
        self, name: str, plugin_version: str
    ) -> PluginPackageRegistration | None: ...


class PluginPortBindingDirectory(Protocol):
    def register_plugin_port_binding(self, binding: PluginPortBinding) -> None: ...


@dataclass(frozen=True)
class ContextApplication:
    registration: PluginUiRegistration
    key: PluginInstanceKey
    selected: ResolvedPlugin
    binding: PluginBinding


def effective_context_applications(
    registry: ContextApplicationRegistry,
    *,
    context_id: ContextId,
    configuration: ResolvedContext,
) -> tuple[ContextApplication, ...]:
    """Each enabled Plugin with a loaded UI, as the Context's execution binds it."""
    if configuration.lineage[-1].context_id != context_id:
        raise ValueError("Application configuration belongs to another Context")
    effective = {
        item.name: item for item in configuration.plugins if item.binding is not None
    }
    applications: list[ContextApplication] = []
    names: set[str] = set()
    for registration in registry.list_plugin_ui_contributions():
        key = registration.instance_key
        if key is None or key.owner_kind is not OwnerScopeKind.CONTEXT:
            continue
        selected = effective.get(key.name)
        if selected is None or selected.binding is None:
            continue
        binding = selected.binding
        if (
            str(selected.origin.context_id) != key.owner_id
            or str(binding.version) != key.plugin_version
        ):
            continue
        if key.name in names:
            raise ValueError("Context Plugin has more than one loaded UI registration")
        names.add(key.name)
        package = registry.plugin_package(key.name, key.plugin_version)
        if package is None or str(package.content_digest) != str(
            binding.content_digest
        ):
            raise ValueError("Context UI does not match the committed Plugin package")
        if registration.plugin_root is None:
            raise ValueError("Loaded Context UI requires its verified asset root")
        applications.append(
            ContextApplication(
                registration=registration, key=key, selected=selected, binding=binding
            )
        )
    return tuple(applications)


def application_descriptor_id(
    context_id: ContextId, name: PluginName
) -> DashboardDescriptorId:
    """The id the Dashboard lists a Context's app under."""
    return DashboardDescriptorId(f"context:{context_id}:plugin:{name}")


def dashboard_application_link(
    dashboard_url: str, application: ContextApplication
) -> str:
    """The Dashboard address of an app's own page in the workspace that owns it.

    The query follows the Dashboard's own URL state: the app center, the local
    connection, the owning Context and the app as the page's focus.
    """
    owner = application.selected.origin.context_id
    focus = {
        "kind": "application",
        "applicationId": application_descriptor_id(owner, application.binding.name),
    }
    query = urlencode(
        {
            "center": "app",
            "connection": "local",
            "context": str(owner),
            "item": json.dumps(focus, separators=(",", ":")),
        }
    )
    return f"{dashboard_url}?{query}"


def _owned_by(application: ContextApplication, context_id: ContextId) -> bool:
    """An app is the Context's own when the Context itself declares its Plugin."""
    return application.selected.origin.context_id == context_id


def owned_context_applications(
    registry: ContextApplicationRegistry,
    *,
    context_id: ContextId,
    configuration: ResolvedContext,
) -> tuple[PluginName, ...]:
    """The Plugins of the Context's own apps; an app inherited from an ancestor is not."""
    return tuple(
        application.binding.name
        for application in effective_context_applications(
            registry, context_id=context_id, configuration=configuration
        )
        if _owned_by(application, context_id)
    )


class _ApplicationRuntimeView(Protocol):
    @property
    def registry(self) -> ContextApplicationRegistry: ...


class ContextApplicationConfigurations(Protocol):
    async def configuration_for_held(
        self, state: ContextState, run_id: InferenceAddress | None = None
    ) -> BuiltContext: ...

    def runtime_for(self, configuration: BuiltContext) -> _ApplicationRuntimeView: ...


class ContextOwnedApplications:
    """Reads a Context's own apps through its current configuration."""

    def __init__(self, configurations: ContextApplicationConfigurations) -> None:
        self._configurations = configurations

    async def owned_held(self, state: ContextState) -> tuple[PluginName, ...]:
        configuration = await self._configurations.configuration_for_held(state)
        return owned_context_applications(
            self._configurations.runtime_for(configuration).registry,
            context_id=state.record.context_id,
            configuration=configuration,
        )


def project_context_applications(
    registry: ContextApplicationRegistry,
    *,
    bindings: PluginPortBindingDirectory,
    context_id: ContextId,
    configuration: ResolvedContext,
    inference_id: InferenceAddress | None = None,
    owned_only: bool = False,
    unavailable_reason: str | None = None,
) -> tuple[DashboardContextApplicationView, ...]:
    """Read the same effective binding as execution; register its exact UI grant.

    ``owned_only`` keeps the apps the Context owns, as the Apps center lists them.
    ``unavailable_reason`` is the refusal a port call of these apps meets now.
    """
    views: list[DashboardContextApplicationView] = []
    for application in effective_context_applications(
        registry, context_id=context_id, configuration=configuration
    ):
        if owned_only and not _owned_by(application, context_id):
            continue
        registration = application.registration
        key = application.key
        binding = application.binding
        grant = PluginPortBinding.create(
            instance_key=key,
            activation_message_id=binding.binding_message_id,
            context_id=context_id,
            inference_id=inference_id,
        )
        bindings.register_plugin_port_binding(grant)
        owner_path = quote(str(context_id), safe="")
        plugin_path = quote(key.name, safe="")
        asset_path = quote(registration.view.path, safe="/")
        command_app = registration.view.command_app
        views.append(
            DashboardContextApplicationView(
                context_id=context_id,
                inference_id=inference_id,
                id=application_descriptor_id(context_id, binding.name),
                title=plugin_display_name(registration.plugin_name),
                src=(
                    f"/bridge/v1/contexts/{grant.binding_id}/{owner_path}/"
                    f"plugins/{plugin_path}/{asset_path}"
                ),
                content_revision=int(str(binding.content_digest)[:12], 16),
                icon=registration.view.icon,
                plugin_name=binding.name,
                plugin_version=binding.version,
                bridge=DashboardBridgeSpecView(
                    bridge_version=registration.view.requires_host_bridge,
                    context_port="perdura.context.get",
                    ports=registration.view.ports,
                    token=grant.binding_id,
                    own_page=bool(command_app and command_app.page_files),
                ),
                unavailable_reason=unavailable_reason,
            )
        )
    return tuple(views)


__all__ = [
    "ContextApplication",
    "ContextApplicationRegistry",
    "ContextOwnedApplications",
    "application_descriptor_id",
    "dashboard_application_link",
    "effective_context_applications",
    "owned_context_applications",
    "project_context_applications",
]
