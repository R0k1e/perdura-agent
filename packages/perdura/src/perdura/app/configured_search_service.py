"""Select one configured keyed search service without materializing credentials."""

import json

from perdura.abi.plugin.configuration import PluginConfigInheritanceUnit
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import ServicePermissionObject
from perdura.abi.plugin.security import SecretBindingMetadata, SecretNotBoundError
from perdura.abi.plugin.web_search_configuration import (
    PreparedWebSearchService,
    WebSearchSettingsPatch,
    web_search_api_key_env,
    web_search_endpoint,
)
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
    plugin_config_value_source,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.primitive.identities import PluginName


def select_configured_search_service(
    configuration: ResolvedContext,
    *,
    lineage: ContextLineage,
    instance: InstanceState,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> PreparedWebSearchService | None:
    """Return None only for the separate active-model route, never a ready-key fallback."""
    if configuration.lineage != lineage.revisions:
        raise ValueError("Search configuration requires its actual current lineage")
    effective = effective_context_plugin_configuration(
        configuration, PluginName("tool-web"), inheritance_units=inheritance_units
    )
    defaults = instance_execution_settings_with_origin(
        instance.settings, plugin_configurations=instance.plugins.configurations
    )
    actual = effective_context_plugin_configuration(
        resolve_context(lineage, defaults=defaults),
        PluginName("tool-web"),
        inheritance_units=inheritance_units,
    )
    if actual != effective:
        raise PermissionError("Search configuration differs from its current source")
    selected = WebSearchSettingsPatch.model_validate(
        {} if effective.config is None else effective.config.values
    ).providers
    if not selected:
        return None
    provider = selected[0]
    sources = tuple(
        plugin_config_value_source(source)
        for source in effective.value_sources
        if source.field_name == "providers" and source.entry_key is None
    )
    if len(sources) != 1:
        raise PermissionError("Selected search provider has no exact declaring source")
    source = sources[0]
    name = web_search_api_key_env(provider)
    if source.owner_kind is OwnerScopeKind.INSTANCE:
        if source.context_origin is not None:
            raise PermissionError("Instance search source cannot name a Context")
        owner = IMProfileOwner.instance()
        binding = next(
            (item for item in instance.settings.secret_bindings if item.name == name),
            None,
        )
        credential_owner = owner
    else:
        index = next(
            (
                index
                for index, revision in enumerate(lineage.revisions)
                if revision == source.context_origin
            ),
            None,
        )
        if index is None:
            raise PermissionError("Search source is absent from the actual lineage")
        owner = IMProfileOwner.context(lineage.nodes[index].context_id)
        prefix = resolve_context(
            lineage.model_copy(update={"nodes": lineage.nodes[: index + 1]}),
            defaults=defaults,
        )
        secret = next((item for item in prefix.secrets if item.name == name), None)
        binding = None if secret is None else secret.binding
        credential_owner = (
            owner
            if secret is None
            else IMProfileOwner.context(secret.origin.context_id)
        )
    if binding is None:
        raise SecretNotBoundError("Selected search service has no actual key binding")
    return PreparedWebSearchService(
        provider=provider,
        target=ServicePermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=owner,
            service_identity=json.dumps(
                ("plugin_configuration", "tool-web", "providers", provider.value),
                separators=(",", ":"),
            ),
            endpoint_identity=web_search_endpoint(provider),
        ),
        credential=SecretBindingMetadata(
            name=binding.name,
            owner=credential_owner,
            binding_identity=binding.binding_identity,
        ),
    )
