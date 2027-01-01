"""Which search service a Context uses now."""

from dataclasses import dataclass

from perdura.abi.plugin.ownership import (
    contribution_owner_chain,
)
from perdura.abi.plugin.permission import (
    ServicePermissionObject,
)
from perdura.abi.plugin.provider import ProviderCapability, ProviderCredentialMode
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchRoute,
    ProviderSearchError,
)
from perdura.abi.plugin.selected_model import (
    SelectedProviderModelMetadata,
    selected_model_service_object,
)
from perdura.abi.plugin.web_search_configuration import PreparedWebSearchService
from perdura.app.configured_search_service import select_configured_search_service
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
)
from perdura.app.secret_materialization import (
    SelectedServiceCredentials,
)
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows


class WebSearchNotConfigured(Exception):
    """web.search has no usable search service: a setup fact, not a permission.

    Expected: the Agent is told what is missing and to tell the user, because
    no approval or retry can supply it.
    """

    def __init__(self, missing: str) -> None:
        self.missing = missing
        super().__init__(missing)

    @property
    def agent_sentence(self) -> str:
        return (
            f"web.search is not set up: {self.missing}. This is a configuration "
            "problem, not a permission: the user can configure "
            "a search service or a model with search."
        )


@dataclass(frozen=True)
class ProviderSearchSelection:
    model: SelectedProviderModelMetadata
    capability: ProviderCapability
    route: PreparedProviderSearchRoute
    target: ServicePermissionObject


def provider_search_selection(
    queries: ContextRuntimeQueries,
    instance: InstanceRows,
    configuration: BuiltContext,
    lineage: ContextLineage,
) -> ProviderSearchSelection:
    """The search of the provider whose model this Context uses."""

    model_id = configuration.settings.default_model_id
    model = (
        None
        if model_id is None
        else selected_provider_model_metadata(instance.settings, model_id)
    )
    if model is None:
        raise WebSearchNotConfigured("no model is selected for this Task")
    capability = queries.runtime_for(
        configuration
    ).registry.provider_registry.resolve_capability(
        str(model.configuration.provider),
        chain=contribution_owner_chain(
            context_lineage=tuple(node.context_id for node in lineage.nodes)
        ),
    )
    if capability is None or capability.search_executor is None:
        raise WebSearchNotConfigured("the selected model's provider offers no search")
    route = capability.prepare_search_route(model.configuration)
    return ProviderSearchSelection(
        model=model,
        capability=capability,
        route=route,
        target=selected_model_service_object(LOCAL_INSTANCE_ID, model),
    )


def search_service_credentials(
    queries: ContextRuntimeQueries,
    instance: InstanceRows,
    target: ServicePermissionObject,
    configuration: BuiltContext,
    lineage: ContextLineage,
) -> SelectedServiceCredentials:
    """The credentials of the service in use, which must still be the target."""

    keyed = configured_search_service(queries, instance, configuration, lineage)
    if keyed is not None:
        if target != keyed.target:
            raise PermissionError("The configured keyed service changed")
        return SelectedServiceCredentials(keyed.target, (keyed.credential,))
    selected = provider_search_selection(queries, instance, configuration, lineage)
    if target != selected.target:
        raise PermissionError("The selected model service changed")
    if selected.model.configuration.args.get("auth_file"):
        raise ProviderSearchError(
            "Provider authentication files require captured File authority",
            retryable=False,
        )
    if selected.capability.credential_mode is ProviderCredentialMode.LOCAL_SUBSCRIPTION:
        if selected.capability.search_credential_preparer is None:
            raise ProviderSearchError(
                "Selected provider login credential authority is unavailable",
                retryable=False,
            )
        return SelectedServiceCredentials(selected.target, (), selected.model.model_id)
    credential = selected.model.api_key_binding
    if selected.capability.requires_api_key and credential is None:
        raise WebSearchNotConfigured("the selected model's provider key is not set")
    return SelectedServiceCredentials(
        selected.target,
        () if credential is None else (credential,),
        selected.model.model_id,
    )


def configured_search_service(
    queries: ContextRuntimeQueries,
    instance: InstanceRows,
    configuration: BuiltContext,
    lineage: ContextLineage,
) -> PreparedWebSearchService | None:
    """The keyed service this Context names, None when it names none."""

    return select_configured_search_service(
        configuration,
        lineage=lineage,
        instance=instance,
        inheritance_units=queries.runtime_for(
            configuration
        ).registry.plugin_config_inheritance_units("tool-web"),
    )
