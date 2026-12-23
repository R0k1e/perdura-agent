"""Prepare and resolve policies from each transport's actual canonical owner."""

from collections.abc import Callable

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextSnapshotPort,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.messages import (
    EmailDeliveryTarget,
    ImDeliveryTarget,
    ProviderTarget,
    delivery_provider_name,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.primitive.identities import ContextId, PluginName
from pydantic import BaseModel


class ContextTransportPreparation:
    def __init__(
        self,
        *,
        instance_state: Callable[[], InstanceState],
        instance_policies: Callable[[str], DeliveryPolicy],
        contexts: ContextSnapshotPort,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
    ) -> None:
        self._instance_state = instance_state
        self._instance_policies = instance_policies
        self._contexts = contexts
        self._configurations = configurations
        self._coordinator = coordinator

    def _owner(
        self, state: ContextState, target: ProviderTarget
    ) -> IMProfileOwner | None:
        gateways = self._instance_state().gateways
        if isinstance(target, ImDeliveryTarget):
            if target.profile_id is None:
                if target.provider != "dashboard" or target.profile_owner is not None:
                    raise ValueError(
                        "A non-Dashboard delivery requires its captured profile"
                    )
                return None
            profile = next(
                (
                    item
                    for item in gateways.profiles
                    if item.profile_id == target.profile_id
                ),
                None,
            )
            if (
                profile is None
                or profile.retired
                or profile.owner != target.profile_owner
                or profile.platform != target.provider
            ):
                raise ContextRuntimeUnavailableError(state.record.context_id)
            return profile.owner
        if isinstance(target, EmailDeliveryTarget):
            if target.route.execution.context_id != state.record.context_id:
                raise ValueError("Email delivery belongs to another Context")
            if target.route.execution.run_id is not None:
                run_by_id(state, target.route.execution.run_id)
            return target.route.owner
        raise ValueError("Unknown canonical delivery target")

    def _email_configuration(
        self, state: ContextState, target: EmailDeliveryTarget
    ) -> ResolvedContext:
        """The configuration an Email is sent under: its Run's, or the Context's now."""

        run_id = target.route.execution.run_id
        if run_id is None:
            return self._configurations.resident_configuration(state.record.context_id)
        return self._configurations.resident_run_configuration(run_by_id(state, run_id))

    async def prepare_held(self, state: ContextState, target: ProviderTarget) -> None:
        self._coordinator.require_held()
        owner = self._owner(state, target)
        if isinstance(target, EmailDeliveryTarget):
            run_id = target.route.execution.run_id
            configuration = (
                self._configurations.resident_configuration(state.record.context_id)
                if run_id is None
                else await self._configurations.run_configuration(
                    run_by_id(state, run_id)
                )
            )
            await self._configurations.prepare_configuration(configuration)
            return
        if owner is not None and owner.scope is OwnerScopeKind.CONTEXT:
            context_id = ContextId(owner.owner_id)
            owner_state = (
                state
                if context_id == state.record.context_id
                else await self._contexts.snapshot(context_id)
            )
            await self._configurations.configuration_for_held(owner_state)

    async def prepare(self, state: ContextState, target: ProviderTarget) -> None:
        async with self._coordinator.hold():
            await self.prepare_held(state, target)

    def __call__(
        self, provider: str, *, state: BaseModel, target: ProviderTarget
    ) -> DeliveryPolicy:
        if (
            not isinstance(state, ContextState)
            or delivery_provider_name(target) != provider
        ):
            raise ValueError("Delivery policy requires its exact Context and target")
        owner = self._owner(state, target)
        if isinstance(target, EmailDeliveryTarget):
            configuration = self._email_configuration(state, target)
            return self._configurations.runtime_for(
                configuration
            ).registry.resolve_delivery_policy(provider)
        if owner is None:
            return self._instance_policies(provider)
        if owner.scope is OwnerScopeKind.INSTANCE:
            if self._instance_state().plugins.binding(PluginName(provider)) is None:
                raise ContextRuntimeUnavailableError(state.record.context_id)
            return self._instance_policies(provider)
        configuration = self._configurations.resident_configuration(
            ContextId(owner.owner_id)
        )
        registry = self._configurations.runtime_for(configuration).registry
        return registry.resolve_delivery_policy(provider)
