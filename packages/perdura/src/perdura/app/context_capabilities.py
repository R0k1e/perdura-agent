"""Agent discovery over the same frozen Plugin runtime used by execution."""

from perdura.abi.context_capabilities import (
    ContextCapabilitiesView,
    ContextDisabledPlugin,
    ContextPluginCapability,
    ContextPluginConfigValue,
    ContextPluginUiLocation,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.context_applications import (
    dashboard_application_link,
    effective_context_applications,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import (
    disclose_config_value,
    effective_context_plugin_configuration,
)
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.plugin_configuration import (
    addressable_entries,
    validate_plugin_config_payload,
)
from perdura.primitive.identities import ContextId, PluginName, RunId


def _configuration_values(
    registry: PluginRegistry,
    configuration: ResolvedContext,
    name: PluginName,
) -> tuple[ContextPluginConfigValue, ...]:
    units = registry.plugin_config_inheritance_units(name)
    effective = effective_context_plugin_configuration(
        configuration,
        name,
        inheritance_units=units,
    )
    if effective.config is None:
        return ()
    values = validate_plugin_config_payload(
        effective.config.values,
        plugin_name=name,
        scope="Context capabilities",
    )
    identity_keys = {unit.field_name: unit.identity_key for unit in units}
    credentials = registry.plugin_config_credential_fields(name)
    projected: list[ContextPluginConfigValue] = []
    for source in effective.value_sources:
        value = values[source.field_name]
        if source.entry_key is not None:
            value = addressable_entries(
                value,
                field_name=source.field_name,
                identity_key=identity_keys[source.field_name],
                context=name,
            )[source.entry_key]
        disclosed = disclose_config_value(
            source.field_name,
            value,
            credential_fields=credentials,
        )
        projected.append(
            ContextPluginConfigValue(
                field_name=source.field_name,
                entry_key=source.entry_key,
                origin=(
                    None if isinstance(source.origin, OwnerScopeKind) else source.origin
                ),
                value=disclosed.value,
                withheld=disclosed.withheld,
                withheld_members=disclosed.withheld_members,
            )
        )
    return tuple(projected)


class ContextCapabilitiesQuery:
    def __init__(self, runtime: ContextRuntimeQueries, *, dashboard_url: str) -> None:
        self._runtime = runtime
        self._dashboard_url = dashboard_url

    async def read(
        self,
        context_id: ContextId,
        run_id: RunId | None = None,
    ) -> ContextCapabilitiesView:
        configuration = await self._runtime.plugin_configuration(context_id, run_id)
        return self.project(configuration, context_id=context_id)

    async def read_held(
        self, state: ContextState, run_id: RunId | None = None
    ) -> ContextCapabilitiesView:
        configuration = await self._runtime.configuration_for_held(state, run_id)
        return self.project(configuration, context_id=state.record.context_id)

    async def app_link_held(self, state: ContextState, name: PluginName) -> str | None:
        """The Dashboard link of the Context's app from this Plugin, if it has one."""
        configuration = await self._runtime.configuration_for_held(state)
        return next(
            (
                dashboard_application_link(self._dashboard_url, application)
                for application in effective_context_applications(
                    self._runtime.runtime_for(configuration).registry,
                    context_id=state.record.context_id,
                    configuration=configuration,
                )
                if application.binding.name == name
            ),
            None,
        )

    def project(
        self,
        configuration: BuiltContext,
        *,
        context_id: ContextId,
    ) -> ContextCapabilitiesView:
        registry = self._runtime.runtime_for(configuration).registry
        applications = {
            item.binding.name: item
            for item in effective_context_applications(
                registry, context_id=context_id, configuration=configuration
            )
        }
        plugins: list[ContextPluginCapability] = []
        disabled: list[ContextDisabledPlugin] = []
        for selected in configuration.plugins:
            binding = selected.binding
            if binding is None:
                disabled.append(
                    ContextDisabledPlugin(name=selected.name, origin=selected.origin)
                )
                continue
            application = applications.get(binding.name)
            ui = (
                None
                if application is None
                else ContextPluginUiLocation(
                    app_link=dashboard_application_link(
                        self._dashboard_url, application
                    ),
                    ports=application.registration.view.ports,
                )
            )
            plugins.append(
                ContextPluginCapability(
                    name=binding.name,
                    version=binding.version,
                    content_digest=binding.content_digest,
                    origin=selected.origin,
                    configuration=_configuration_values(
                        registry, configuration, binding.name
                    ),
                    ui=ui,
                )
            )
        return ContextCapabilitiesView(
            context_id=context_id,
            lineage=configuration.lineage,
            plugins=tuple(plugins),
            disabled_plugins=tuple(disabled),
            tools=registry.build_context_tool_docs_snapshot(configuration),
        )


__all__ = ["ContextCapabilitiesQuery"]
