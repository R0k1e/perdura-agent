"""Default agent inference provider contracts and registry.

Provider capability is a host-facing surface contract. It is not a standalone
plugin taxonomy entry or a second plugin package kind.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
    PluginContributionOwner,
    format_contribution_owner,
    format_contribution_owner_chain,
)
from perdura.abi.plugin.provider import (
    ProviderCapability,
    ProviderDescriptor,
    ProviderSandboxEnvMutator,
    ProviderSpec,
)


@dataclass(frozen=True)
class ProviderSpecRegistration:
    """One provider spec, the owner that registered it, and where it is bound.

    ``owner`` is the identity a resolution answered with: two scopes may hold
    specs of the same name, so anything caching what a resolution produced must
    key on this rather than on the spec name.
    """

    spec: ProviderSpec
    owner: str
    scope: PluginContributionOwner
    warmups: tuple[Callable[[], object], ...]


class ProviderRegistry:
    """Provider specs stored against the owner scope that contributed them.

    A configured provider name is unique within one owner scope, and a reader
    resolves it along the Task -> Job -> Instance chain, so a Job may bind a
    package that the Instance already binds.
    """

    def __init__(self) -> None:
        self._registrations: dict[
            PluginContributionOwner, dict[str, ProviderSpecRegistration]
        ] = {}

    def register(
        self,
        spec: ProviderSpec,
        *,
        owner: str,
        scope: PluginContributionOwner,
        warmups: tuple[Callable[[], object], ...] = (),
    ) -> None:
        scoped = self._registrations.setdefault(scope, {})
        if spec.name in scoped:
            raise ValueError(
                "ProviderRegistry.register: duplicate provider spec "
                f"name={spec.name!r} scope={format_contribution_owner(scope)!r} "
                f"owner={owner!r} "
                f"registered_by={scoped[spec.name].owner!r}"
            )
        for provider_name in spec.provider_names:
            conflicting = self._scoped_provider_name(provider_name, scope)
            if conflicting is not None:
                raise ValueError(
                    "ProviderRegistry.register: duplicate provider name "
                    f"provider={provider_name!r} "
                    f"scope={format_contribution_owner(scope)!r} owner={owner!r} "
                    f"registered_by={conflicting.owner!r}"
                )
        scoped[spec.name] = ProviderSpecRegistration(
            spec=spec,
            owner=owner,
            scope=scope,
            warmups=warmups,
        )

    def release_owner(self, owner: str) -> None:
        """Release every provider spec this registration owner contributed."""

        for scope, scoped in tuple(self._registrations.items()):
            retained = {
                name: registration
                for name, registration in scoped.items()
                if registration.owner != owner
            }
            if retained:
                self._registrations[scope] = retained
                continue
            self._registrations.pop(scope, None)

    def specs_for_owner(self, owner: str) -> tuple[ProviderSpec, ...]:
        return tuple(
            registration.spec
            for scoped in self._registrations.values()
            for registration in scoped.values()
            if registration.owner == owner
        )

    def _scoped_provider_name(
        self,
        provider_name: str,
        scope: PluginContributionOwner,
    ) -> ProviderSpecRegistration | None:
        normalized = provider_name.strip().lower()
        for registration in self._registrations.get(scope, {}).values():
            if normalized in registration.spec.provider_names:
                return registration
        return None

    def _resolved_registrations(
        self,
        chain: ContributionOwnerChain,
    ) -> tuple[ProviderSpecRegistration, ...]:
        """Collect the nearest owner's spec for every configured provider name."""

        resolved: dict[str, ProviderSpecRegistration] = {}
        for owner in chain:
            for name, registration in self._registrations.get(owner, {}).items():
                if name in resolved:
                    continue
                resolved[name] = registration
        return tuple(resolved.values())

    def _resolved_specs(
        self, chain: ContributionOwnerChain
    ) -> tuple[ProviderSpec, ...]:
        return tuple(item.spec for item in self._resolved_registrations(chain))

    def require(
        self,
        provider_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> ProviderSpec:
        return self.require_registration(provider_name, chain=chain).spec

    def require_registration(
        self,
        provider_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> ProviderSpecRegistration:
        registration = self.resolve_registration(provider_name, chain=chain)
        if registration is None:
            available = ", ".join(self.list_catalog_provider_names(chain=chain))
            raise ValueError(
                "ProviderRegistry.require: "
                f"provider={provider_name!r} is not registered; "
                f"chain=[{format_contribution_owner_chain(chain)}] "
                f"available=[{available}]"
            )
        return registration

    def resolve_registration(
        self,
        provider_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> ProviderSpecRegistration | None:
        for owner in chain:
            registration = self._scoped_provider_name(provider_name, owner)
            if registration is not None:
                return registration
        return None

    def get(
        self,
        provider_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> ProviderSpec | None:
        registration = self.resolve_registration(provider_name, chain=chain)
        if registration is None:
            return None
        return registration.spec

    def resolve_capability(
        self,
        provider_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> ProviderCapability | None:
        spec = self.get(provider_name, chain=chain)
        if spec is None:
            return None
        return spec.capability_for(provider_name)

    def list_catalog_provider_names(
        self,
        *,
        chain: ContributionOwnerChain,
    ) -> tuple[str, ...]:
        names: set[str] = set()
        for spec in self._resolved_specs(chain):
            names.update(spec.catalog_names)
        return tuple(sorted(names))

    def list_provider_descriptors(
        self,
        *,
        chain: ContributionOwnerChain,
    ) -> tuple[ProviderDescriptor, ...]:
        return tuple(
            self.require(provider_name, chain=chain)
            .capability_for(provider_name)
            .descriptor()
            for provider_name in self.list_catalog_provider_names(chain=chain)
        )

    def warmups(
        self, *, chain: ContributionOwnerChain
    ) -> tuple[Callable[[], object], ...]:
        return tuple(
            load
            for item in self._resolved_registrations(chain)
            for load in item.warmups
        )

    def sandbox_env_mutators(
        self,
        *,
        chain: ContributionOwnerChain,
    ) -> tuple[ProviderSandboxEnvMutator, ...]:
        return tuple(
            spec.sandbox_env_mutator
            for spec in self._resolved_specs(chain)
            if spec.sandbox_env_mutator is not None
        )


__all__ = [
    "ProviderRegistry",
    "ProviderSpecRegistration",
]
