"""Bind registered providers to exact resolved Context secret revisions."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.kernel.context.authorization import require_not_forbidden
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId, RunId, SecretRevision


@dataclass(frozen=True)
class SameRunSecretWrites:
    now_at_once: Callable[[ContextId], ContextNow]
    backend: SecretOperationPort

    def require_allowed(
        self, configuration: ResolvedContext, binding: SecretBindingMetadata
    ) -> None:
        """Refuse a value that a rule stored by now forbids this Context."""
        require_not_forbidden(
            ContextLineage(
                nodes=tuple(
                    self.now_at_once(origin.context_id).record
                    for origin in configuration.lineage
                )
            ),
            secret_binding_object(LOCAL_INSTANCE_ID, binding),
        )

    def configured_binding(
        self, *, configuration: ResolvedContext, name: str
    ) -> tuple[SecretBindingKey, SecretRevision, SecretBindingMetadata] | None:
        """Verify the admitted lifetime against the current declaring records."""
        selected = next(
            (item for item in configuration.secrets if item.name == name), None
        )
        if selected is None or selected.binding is None:
            return None
        for origin in reversed(configuration.lineage):
            state = self.now_at_once(origin.context_id)
            if (
                state.record.context_id != origin.context_id
                or state.record.lifecycle is not ContextLifecycle.OPEN
                or name in state.record.declarations.disabled_secrets
            ):
                return None
            binding = next(
                (
                    item
                    for item in state.record.declarations.secret_bindings
                    if item.name == name
                ),
                None,
            )
            if binding is None:
                continue
            if (
                origin.context_id != selected.origin.context_id
                or binding.binding_identity != selected.binding.binding_identity
            ):
                return None
            return (
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.CONTEXT,
                    owner_id=str(origin.context_id),
                    name=name,
                ),
                binding.revision,
                SecretBindingMetadata(
                    name=binding.name,
                    owner=IMProfileOwner.context(origin.context_id),
                    binding_identity=binding.binding_identity,
                ),
            )
        return None


@dataclass(frozen=True)
class ConfiguredContextSecretResolvers:
    configuration: ResolvedContext
    backend: SecretOperationPort
    same_run_writes: SameRunSecretWrites | None = None

    def secret_reads(self) -> tuple[Callable[[], object], ...]:
        """A read of each value that a resolver of this Context may be asked for."""

        resolver = self(
            context_id=self.configuration.lineage[-1].context_id, run_id=None
        )
        return tuple(
            partial(resolver.resolve, str(item.name))
            for item in self.configuration.secrets
            if item.binding is not None
        )

    def __call__(
        self, *, context_id: ContextId, run_id: RunId | None
    ) -> SecretResolver:
        if context_id != self.configuration.lineage[-1].context_id:
            raise ValueError("Secret resolver caller does not own this configuration")

        def selected_binding(
            name: str,
        ) -> tuple[SecretBindingKey, SecretRevision, SecretBindingMetadata] | None:
            if self.same_run_writes is None:
                return None
            return self.same_run_writes.configured_binding(
                configuration=self.configuration, name=name
            )

        def resolve(name: str) -> str | None:
            selected = selected_binding(name)
            if selected is None or self.same_run_writes is None:
                return None
            address, revision, metadata = selected
            self.same_run_writes.require_allowed(self.configuration, metadata)
            return self.backend.resolve(address, revision)

        def binding_metadata(name: str) -> SecretBindingMetadata | None:
            selected = selected_binding(name)
            return None if selected is None else selected[2]

        return SecretResolver(
            resolve_instance_secret=resolve, binding_metadata=binding_metadata
        )
