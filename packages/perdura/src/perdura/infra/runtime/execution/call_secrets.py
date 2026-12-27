"""The secrets one call may use, and their values."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

from perdura.abi.json import (
    JsonObject,
)
from perdura.abi.plugin.configuration import PluginConfigInheritanceUnit
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
)
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionDisclosureContext,
    PermissionRequirement,
)
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    declared_secret_leaves,
    fill_secret_leaves,
    leaves_secret_names,
)
from perdura.abi.plugin.secret_materialization import (
    MaterializedSecretBindings,
    SecretMaterializationRequest,
)
from perdura.abi.plugin.security import (
    SecretBindingMetadata,
    SecretNotBoundError,
    SecretResolverPort,
)
from perdura.app.secret_materialization import (
    SelectedServiceCredentials,
    current_secret_binding,
    materialize_current_secrets,
    materialized_secret_resolver,
    select_messaging_binding_configuration,
    select_messaging_secret_bindings,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.secret_reads import read_secrets
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.search_services import search_service_credentials
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    ResolvedContext,
)
from perdura.kernel.instance.rows import InstanceRows

type SecretUse = Callable[
    [
        ContextLineage,
        tuple[PermissionRequirement, ...],
        tuple[PermissionRequirement, ...],
        PermissionDisclosureContext,
    ],
    Awaitable[None],
]
"""Permits the use of secrets: what is required, and what of it is owned."""


@dataclass(frozen=True)
class CallSecrets:
    call: RecordedCall
    instance_state: Callable[[], InstanceRows]
    backend: SecretOperationPort

    async def messaging_bindings(
        self, account: MessagingAccountPermissionObject
    ) -> dict[str, SecretBindingMetadata]:
        async with self.call.coordinator.held():
            state = await self.call.live_held()
            await self.call.may_read_context_held(
                "Read the actual selected messaging profile's credential metadata"
            )
            queries = self.call.configurations
            lineage = await queries.lineage_for_held(state)
            configuration = await queries.prepared_lineage(lineage)
            inheritance_units = queries.runtime_for(
                configuration
            ).registry.plugin_config_inheritance_units(account.platform)
            return select_messaging_secret_bindings(
                account,
                configuration=configuration,
                binding_configuration=self._messaging_binding_configuration_held(
                    account, configuration, lineage, inheritance_units
                ),
                instance=self.instance_state(),
                inheritance_units=inheritance_units,
            )

    def _messaging_binding_configuration_held(
        self,
        account: MessagingAccountPermissionObject | None,
        configuration: ResolvedContext,
        lineage: ContextLineage,
        inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
    ) -> ResolvedContext | None:
        self.call.coordinator.require_held()
        queries = self.call.configurations
        return select_messaging_binding_configuration(
            account,
            configuration=configuration,
            lineage=lineage,
            inheritance_units=inheritance_units,
            resolve_lineage=queries.resolve_lineage,
        )

    async def resolve_inputs(
        self, tool_name: str, arguments: JsonObject
    ) -> ResolvedSecretArguments | None:
        configurations = self.call.configurations
        configuration = await configurations.prepared_resident(self.call.context_id)
        inputs = configurations.runtime_for(
            configuration
        ).registry.resolve_tool_secret_inputs(tool_name)
        # A tool that declares no secret input accepts no reference: the call
        # is refused here rather than running with the reference as text.
        leaves = declared_secret_leaves(arguments, inputs)
        if not leaves:
            return None
        bindings = await self._current_secret_bindings(leaves_secret_names(leaves))
        resolver = await self.materialize(
            SecretMaterializationRequest(bindings=bindings)
        )
        return fill_secret_leaves(arguments, leaves, resolver, bindings)

    async def _current_secret_bindings(
        self, names: tuple[str, ...]
    ) -> tuple[SecretBindingMetadata, ...]:
        async with self.call.coordinator.held():
            queries = self.call.configurations
            state = await self.call.live_held()
            configuration = queries.resolve_lineage(
                await queries.lineage_for_held(state)
            )
            instance = self.instance_state()
            selected: list[SecretBindingMetadata] = []
            for name in names:
                binding = current_secret_binding(
                    name, configuration=configuration, instance=instance
                )
                if binding is None:
                    raise SecretNotBoundError(
                        f"Secret reference has no committed binding; name={name!r}"
                    )
                selected.append(binding)
            return tuple(selected)

    async def materialize(
        self, request: SecretMaterializationRequest
    ) -> SecretResolverPort:
        if not request.bindings and request.account is None and request.service is None:
            return materialized_secret_resolver(MaterializedSecretBindings(()))

        async def authorize(
            lineage: ContextLineage,
            requirements: tuple[PermissionRequirement, ...],
            ownership: tuple[PermissionRequirement, ...],
            disclosure: PermissionDisclosureContext,
        ) -> None:
            del lineage
            await self.call.require_permissions_held(
                requirements,
                reason="Use the exact opaque bindings inside this Host effect without exporting values",
                ownership=ownership,
                disclosure=disclosure,
            )

        async def attempt() -> SecretResolverPort:
            return await self.materialize_held(
                request, await self.call.live_held(), authorize
            )

        return await read_secrets(self.call.coordinator.hold, attempt)

    async def materialize_held(
        self,
        request: SecretMaterializationRequest,
        state: ContextNow,
        authorize: SecretUse,
    ) -> SecretResolverPort:
        self.call.coordinator.require_held()
        queries = self.call.configurations
        lineage = await queries.lineage_for_held(state)
        configuration = await queries.prepared_lineage(lineage)
        inheritance_units = (
            ()
            if request.account is None
            else queries.runtime_for(
                configuration
            ).registry.plugin_config_inheritance_units(request.account.platform)
        )

        def built(current: ResolvedContext) -> BuiltContext:
            # The same lineage selects the view that was built above.
            if queries.materialized_runtime(current) is None:
                raise PermissionError("The Context closed before its secrets were used")
            return BuiltContext(current)

        def binding_configuration(current: ResolvedContext) -> ResolvedContext | None:
            if request.service is None:
                return self._messaging_binding_configuration_held(
                    request.account, current, lineage, inheritance_units
                )
            selected = search_service_credentials(
                queries, self.instance_state(), request.service, built(current), lineage
            )
            if selected.target.owner.scope is OwnerScopeKind.INSTANCE:
                return None
            for index, node in enumerate(lineage.nodes):
                if node.context_id == selected.target.owner.owner_id:
                    return queries.resolve_lineage(
                        lineage.model_copy(update={"nodes": lineage.nodes[: index + 1]})
                    )
            raise PermissionError(
                "Search declaring owner is absent from current lineage"
            )

        def service_selection(
            current: ResolvedContext,
        ) -> SelectedServiceCredentials | None:
            target = request.service
            if target is None:
                return None
            return search_service_credentials(
                queries, self.instance_state(), target, built(current), lineage
            )

        resolver = await materialize_current_secrets(
            request,
            context_id=self.call.context_id,
            current_configuration=lambda: queries.resolve_lineage(lineage),
            binding_configuration=binding_configuration,
            instance_state=self.instance_state,
            inheritance_units=inheritance_units,
            authorize=partial(authorize, lineage),
            backend=self.backend,
            configured_service=service_selection,
        )
        for binding in request.bindings:
            self.call.hand_out(resolver.resolve(str(binding.name)))
        return resolver
