"""Choose the service of a search, and say whether it is still that one."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.search_admission import (
    WEB_SEARCH_START,
    ConfiguredSearchAdmission,
    ModelSearchAdmission,
    SearchAdmission,
    SearchImplementationPin,
)
from perdura.abi.execution.syscall import (
    OperationPhase,
    SyscallName,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    PluginInstanceKey,
    contribution_owner_chain,
)
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider import ProviderCredentialMode
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchPort,
    ProviderSearchRequest,
    ProviderSearchRow,
    WebSearchProvider,
)
from perdura.abi.plugin.secret_materialization import (
    SecretMaterializationRequest,
)
from perdura.abi.plugin.security import (
    SecretMaskedError,
    SecretNotBoundError,
    SecretResolverPort,
    secret_mask,
)
from perdura.abi.plugin.selected_model import (
    SelectedProviderModelMetadata,
)
from perdura.abi.plugin.web_search_configuration import PreparedWebSearchService
from perdura.app.context_actor_access import (
    ContextAccessDenied,
)
from perdura.app.secret_reads import read_secrets
from perdura.infra.runtime.execution.call_secrets import CallSecrets
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.search_services import (
    WebSearchNotConfigured,
    configured_search_service,
    provider_search_selection,
    search_service_credentials,
)
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.permissions import (
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.primitive.identities import OperationId


@dataclass(frozen=True)
class _PreparedProviderSearch:
    target: ServicePermissionObject
    host_admission: ModelSearchAdmission
    _invoke: Callable[
        [str, int, LocalDeadline | None],
        Awaitable[tuple[ProviderSearchRow, ...]],
    ] = field(repr=False)

    def bind(self, operation_id: OperationId) -> PreparedProviderSearchPort:
        del operation_id
        return self

    async def invoke(
        self, query: str, num_results: int, deadline: LocalDeadline | None
    ) -> tuple[ProviderSearchRow, ...]:
        return await self._invoke(query, num_results, deadline)


@dataclass(frozen=True)
class SearchSelection:
    call: RecordedCall
    secrets: CallSecrets
    instance_state: Callable[[], InstanceRows]

    def _search_implementation_held(
        self,
        configuration: BuiltContext,
        lineage: ContextLineage,
        provider_name: str | None,
    ) -> SearchImplementationPin:
        queries = self.call.configurations
        registry = queries.runtime_for(configuration).registry
        registration = (
            None
            if provider_name is None
            else registry.provider_registry.resolve_registration(
                provider_name,
                chain=contribution_owner_chain(
                    context_lineage=tuple(node.context_id for node in lineage.nodes)
                ),
            )
        )
        if provider_name is not None and registration is None:
            raise ContextAccessDenied("Search provider registration is absent")
        candidates = tuple(
            item
            for item in configuration.plugins
            if item.binding is not None
            and (
                item.name == "tool-web"
                if registration is None
                else PluginInstanceKey(
                    owner_kind=OwnerScopeKind.CONTEXT,
                    owner_id=item.origin.context_id,
                    name=item.name,
                    plugin_version=item.binding.version,
                ).registry_key
                == registration.owner
                and registration.scope
                == (OwnerScopeKind.CONTEXT, item.origin.context_id)
            )
        )
        if len(candidates) != 1 or candidates[0].binding is None:
            raise ContextAccessDenied(
                "Search implementation has no exact native binding"
            )
        item = candidates[0]
        binding = item.binding
        if binding is None:
            raise ContextAccessDenied("Search binding is absent")
        package = registry.plugin_package(item.name, binding.version)
        if package is None or package.content_digest != binding.content_digest:
            raise ContextAccessDenied("Search package differs from its native binding")
        return SearchImplementationPin(
            owner=IMProfileOwner.context(item.origin.context_id),
            binding=binding,
            spec_name=None if registration is None else registration.spec.name,
        )

    def _search_admission_held(
        self,
        configuration: BuiltContext,
        lineage: ContextLineage,
    ) -> SearchAdmission:
        keyed = configured_search_service(
            self.call.configurations, self.instance_state(), configuration, lineage
        )
        if keyed is not None:
            return ConfiguredSearchAdmission(
                service=keyed.target,
                bindings=(keyed.credential,),
                provider=keyed.provider,
                implementation=self._search_implementation_held(
                    configuration, lineage, None
                ),
            )
        selected = provider_search_selection(
            self.call.configurations, self.instance_state(), configuration, lineage
        )
        credentials = search_service_credentials(
            self.call.configurations,
            self.instance_state(),
            selected.target,
            configuration,
            lineage,
        )
        return ModelSearchAdmission(
            service=selected.target,
            bindings=credentials.bindings,
            model_id=selected.model.model_id,
            definition_message_id=selected.model.definition_message_id,
            provider_name=str(selected.model.configuration.provider),
            implementation=self._search_implementation_held(
                configuration, lineage, str(selected.model.configuration.provider)
            ),
        )

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        async with self.call.coordinator.held():
            await self.configured_service(provider)
            state = await self.call.live_held()
            queries = self.call.configurations
            lineage = await queries.lineage_for_held(state)
            admission = self._search_admission_held(
                await queries.prepared_lineage(lineage), lineage
            )
            if (
                not isinstance(admission, ConfiguredSearchAdmission)
                or admission.provider != provider
            ):
                raise ContextAccessDenied("Configured search selection changed")
            await self.call.require_permissions_held(
                admission.requirements,
                ownership=(),
                reason="Use the actual configured search service",
            )
            return admission

    def _require_search_permitted(
        self,
        admission: SearchAdmission,
        lineage: ContextLineage,
        requirements: tuple[PermissionRequirement, ...],
        disclosure: PermissionDisclosureContext,
    ) -> None:
        """Ask the rules in force now, without a card: nobody waits for one."""

        if not set(requirements).issubset(admission.requirements):
            raise ContextAccessDenied("The search was not admitted for these objects")
        context_read = self.call.context_read_requirement()
        decision = resolve_context_permissions(
            lineage,
            (context_read, *requirements),
            goal_epoch=lineage.nodes[-1].permission_goal_epoch,
            # That the search was admitted grants no use of a service or secret.
            ownership=(context_read,),
        )
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                disclosure=disclosure,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        if not decision.permits_effect:
            raise PermissionUnavailableError(
                decision.missing,
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                disclosure=disclosure,
            )

    async def _running_search_held(self, admission: SearchAdmission) -> ContextNow:
        """Refuse to go on with a search whose service is not the admitted one now.

        A search goes on after its code, while its Context is paused and under
        changed instructions, so this is not `live_held`.
        """

        self.call.coordinator.require_held()
        state, source = await self.call.read(
            lambda rows: (context_now(rows), self.call.recorded(rows))
        )
        if source.request.name != SyscallName(WEB_SEARCH_START):
            raise ContextAccessDenied("Only a search uses the admission of a search")
        not_live = PermissionUnavailableError(
            admission.requirements,
            reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
            disclosure=admission.disclosure,
        )
        if (
            source.phase is not OperationPhase.EXECUTING
            or state.record.lifecycle is not ContextLifecycle.OPEN
        ):
            raise not_live
        queries = self.call.configurations
        lineage = await queries.lineage_for_held(state)
        try:
            actual = self._search_admission_held(
                await queries.prepared_lineage(lineage), lineage
            )
        except (PermissionError, SecretNotBoundError, WebSearchNotConfigured):
            raise not_live from None
        if actual != admission:
            raise not_live
        self._require_search_permitted(
            admission, lineage, admission.requirements, admission.disclosure
        )
        return state

    async def running_search_secrets(
        self, admission: SearchAdmission
    ) -> SecretResolverPort:
        async def attempt() -> SecretResolverPort:
            state = await self._running_search_held(admission)

            async def authorize(
                lineage: ContextLineage,
                requirements: tuple[PermissionRequirement, ...],
                ownership: tuple[PermissionRequirement, ...],
                disclosure: PermissionDisclosureContext,
            ) -> None:
                del ownership
                self._require_search_permitted(
                    admission, lineage, requirements, disclosure
                )

            return await self.secrets.materialize_held(
                SecretMaterializationRequest(
                    bindings=admission.bindings, service=admission.service
                ),
                state,
                authorize,
            )

        return await read_secrets(self.call.coordinator.hold, attempt)

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        async with self.call.coordinator.held():
            state = await self.call.live_held()
            queries = self.call.configurations
            await self.call.may_read_context_held(
                "Read the actual selected model service"
            )
            lineage = await queries.lineage_for_held(state)
            configuration = await queries.prepared_lineage(lineage)
            if (
                configured_search_service(
                    self.call.configurations,
                    self.instance_state(),
                    configuration,
                    lineage,
                )
                is not None
            ):
                raise PermissionError(
                    "An explicitly selected keyed service cannot fall back"
                )
            actual = provider_search_selection(
                self.call.configurations, self.instance_state(), configuration, lineage
            )
            if selected != actual.model:
                raise PermissionError(
                    "The selected model changed before search preparation"
                )
            admission = self._search_admission_held(configuration, lineage)
            if not isinstance(admission, ModelSearchAdmission):
                raise ContextAccessDenied("Provider search selection changed")
            await self.call.require_permissions_held(
                admission.requirements,
                ownership=(),
                reason="Use the actual model's declared search service",
                disclosure=admission.disclosure,
            )
            private_presentation = (
                actual.route.api_base,
                actual.route.endpoint_identity,
                *(str(binding.name) for binding in admission.bindings),
                *(str(binding.binding_identity) for binding in admission.bindings),
            )
            used_credentials: list[str] = []

            async def invoke(
                query: str,
                num_results: int,
                deadline: LocalDeadline | None,
            ) -> tuple[ProviderSearchRow, ...]:
                async def admit_credential_resend() -> None:
                    async with self.call.coordinator.hold():
                        await self._running_search_held(admission)

                resolver = await self.running_search_secrets(admission)
                value = (
                    None
                    if not admission.bindings
                    else resolver.resolve(str(admission.bindings[0].name))
                )
                if value is not None and value not in used_credentials:
                    used_credentials.append(value)
                executor = actual.capability.search_executor
                if executor is None:
                    raise RuntimeError("The admitted provider search has no executor")
                try:
                    if (
                        actual.capability.credential_mode
                        is ProviderCredentialMode.LOCAL_SUBSCRIPTION
                    ):
                        preparer = actual.capability.search_credential_preparer
                        if preparer is None:
                            raise RuntimeError(
                                "The admitted login credential producer is absent"
                            )
                        # Before it sends a login it read again, the provider asks
                        # whether this search may still go on.
                        materialized = await preparer(actual.model.configuration)
                        executor = materialized.executor
                        for form in materialized.mask.forms:
                            if form not in used_credentials:
                                used_credentials.append(form)
                    rows = await executor(
                        ProviderSearchRequest(
                            query=query,
                            num_results=num_results,
                            egress=host_egress,
                            model=actual.route.model,
                            api_base=actual.route.api_base,
                            api_key=value,
                            deadline=deadline,
                            admit_credential_resend=admit_credential_resend,
                        )
                    )
                except (PermissionDeniedError, PermissionUnavailableError):
                    # Preserve the Host's structured admission refusal.
                    raise
                except Exception as error:
                    while isinstance(error, SecretMaskedError):
                        for form in error.mask.forms:
                            if form not in used_credentials:
                                used_credentials.append(form)
                        error = error.error
                    mask = secret_mask((*private_presentation, *used_credentials))
                    if mask:
                        raise SecretMaskedError(error, mask) from None
                    raise
                mask = secret_mask((*private_presentation, *used_credentials))
                return tuple(
                    ProviderSearchRow(
                        title=mask.text(row.title),
                        url=mask.text(row.url),
                        snippet=None if row.snippet is None else mask.text(row.snippet),
                    )
                    for row in rows
                )

            return _PreparedProviderSearch(actual.target, admission, invoke)

    async def configured_service(
        self, provider: WebSearchProvider
    ) -> PreparedWebSearchService:
        """The configured service of this provider, without its key."""

        async with self.call.coordinator.held():
            state = await self.call.live_held()
            await self.call.may_read_context_held(
                "Read the actual configured search service"
            )
            queries = self.call.configurations
            lineage = await queries.lineage_for_held(state)
            selected = configured_search_service(
                self.call.configurations,
                self.instance_state(),
                await queries.prepared_lineage(lineage),
                lineage,
            )
            if selected is None or selected.provider != provider:
                raise PermissionError(
                    "Search provider is not the actual configured singleton"
                )
            return selected
