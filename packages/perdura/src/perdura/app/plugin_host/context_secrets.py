"""Bind registered providers to exact resolved Context secret revisions."""

from collections.abc import Callable
from dataclasses import dataclass

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.app.context_agent_secrets import context_secret_write_command_id
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationKind,
    SecretOperationPort,
    SecretOperationState,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import ContextId, RunId, SecretRevision


@dataclass(frozen=True)
class SameRunSecretWrites:
    resident_state: Callable[[ContextId], ContextState]
    backend: SecretOperationPort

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
            state = self.resident_state(origin.context_id)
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

    def resolve(
        self,
        *,
        configuration: ResolvedContext,
        context_id: ContextId,
        run_id: RunId,
        name: str,
    ) -> str | None:
        selected = self.committed_binding(
            configuration=configuration,
            context_id=context_id,
            run_id=run_id,
            name=name,
        )
        if selected is None:
            return None
        binding, revision, _metadata = selected
        return self.backend.resolve(binding, revision)

    def committed_binding(
        self,
        *,
        configuration: ResolvedContext,
        context_id: ContextId,
        run_id: RunId,
        name: str,
    ) -> tuple[SecretBindingKey, SecretRevision, SecretBindingMetadata] | None:
        state = self.resident_state(context_id)
        if state.record.context_id != context_id:
            return None
        try:
            run = run_by_id(state, run_id)
        except ValueError:
            return None
        if (
            run is None
            or run.invocation.context_id != context_id
            or run.configuration != configuration
        ):
            return None
        for operation in reversed(state.operations.of_run(run_id)):
            arguments = operation.request.arguments
            if (
                operation.context_id != context_id
                or operation.run_id != run_id
                or operation.request.name != ContextHostOperation.STORE_SECRET.value
                or operation.outcome is not OperationOutcome.SUCCEEDED
                or not isinstance(arguments, dict)
                or arguments.get("context_id") != context_id
                or arguments.get("name") != name
            ):
                continue
            if operation.result is None or operation.result.value != OpaqueSecretRef(
                name=name
            ).model_dump(mode="json"):
                return None
            command_id = context_secret_write_command_id(
                ContextCaller(
                    context_id=context_id,
                    run_id=run_id,
                    operation_id=operation.operation_id,
                ),
                context_id,
            )
            receipt = self.backend.receipt(command_id)
            binding = SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=str(context_id),
                name=name,
            )
            if (
                receipt is None
                or receipt.command_id != command_id
                or receipt.kind is not SecretOperationKind.SET
                or receipt.state is not SecretOperationState.FINALIZED
                or receipt.binding != binding
                or receipt.revision is None
                or not self.backend.verify_issued_receipt(receipt)
            ):
                return None
            current = next(
                (
                    item
                    for item in state.record.declarations.secret_bindings
                    if item.name == name
                ),
                None,
            )
            if current is None or name in state.record.declarations.disabled_secrets:
                return None
            if current.binding_identity != derive_secret_binding_id(
                command_id, current.name
            ):
                continue
            return (
                binding,
                current.revision,
                SecretBindingMetadata(
                    name=current.name,
                    owner=IMProfileOwner.context(context_id),
                    binding_identity=current.binding_identity,
                ),
            )
        return None


@dataclass(frozen=True)
class ConfiguredContextSecretResolvers:
    configuration: ResolvedContext
    backend: SecretOperationPort
    same_run_writes: SameRunSecretWrites | None = None

    def __call__(
        self, *, context_id: ContextId, run_id: RunId | None
    ) -> SecretResolver:
        if context_id != self.configuration.lineage[-1].context_id:
            raise ValueError("Secret resolver caller does not own this configuration")
        configuration = self.configuration
        if run_id is not None:
            if self.same_run_writes is None:
                raise ValueError(
                    "Execution credentials require a canonical Context state reader"
                )
            state = self.same_run_writes.resident_state(context_id)
            if state.record.context_id != context_id:
                raise ValueError(
                    "Context credential has no committed execution configuration"
                )
            try:
                execution = run_by_id(state, run_id)
            except ValueError as error:
                raise ValueError(
                    "Context credential has no committed execution configuration"
                ) from error
            if execution.invocation.context_id != context_id:
                raise ValueError(
                    "Context credential has no committed execution configuration"
                )
            configuration = execution.configuration

        def selected_binding(
            name: str,
        ) -> tuple[SecretBindingKey, SecretRevision, SecretBindingMetadata] | None:
            if self.same_run_writes is None:
                return None
            selected = self.same_run_writes.configured_binding(
                configuration=configuration, name=name
            )
            if selected is not None:
                return selected
            if run_id is not None:
                return self.same_run_writes.committed_binding(
                    configuration=configuration,
                    context_id=context_id,
                    run_id=run_id,
                    name=name,
                )
            return None

        def resolve(name: str) -> str | None:
            selected = selected_binding(name)
            if selected is None:
                return None
            address, revision, _metadata = selected
            return self.backend.resolve(address, revision)

        def binding_metadata(name: str) -> SecretBindingMetadata | None:
            selected = selected_binding(name)
            return None if selected is None else selected[2]

        return SecretResolver(
            resolve_instance_secret=resolve, binding_metadata=binding_metadata
        )
