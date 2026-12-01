"""Application contract for owner-scoped secret operations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import (
    CommandId,
    SecretRevision,
)
from perdura.primitive.secret_identity import canonical_secret_name
from pydantic import BaseModel, ConfigDict, field_validator

if TYPE_CHECKING:
    from perdura.kernel.execution.directives import RunActivation


class SecretBindingOwnerKind(StrEnum):
    INSTANCE = "instance"
    CONTEXT = "context"


class SecretBindingKey(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_kind: SecretBindingOwnerKind
    owner_id: str
    name: str

    @field_validator("name")
    @classmethod
    def _require_non_empty_text(cls, value: str) -> str:
        return str(canonical_secret_name(value))

    @field_validator("owner_id")
    @classmethod
    def _require_owner_identity(cls, value: str) -> str:
        if not value:
            raise ValueError("Secret owner identity cannot be empty")
        return value


class SecretOperationKind(StrEnum):
    SET = "set"
    REMOVE = "remove"


class SecretOperationState(StrEnum):
    PREPARED = "prepared"
    DOMAIN_COMMITTED = "domain_committed"
    FINALIZED = "finalized"
    ABORTED = "aborted"


class SecretOperationReceipt(BaseModel):
    """Redacted durable evidence for one secret-backend operation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: CommandId
    kind: SecretOperationKind
    binding: SecretBindingKey
    revision: SecretRevision | None
    state: SecretOperationState


class CommittedSecretBinding(BaseModel):
    """Opaque evidence returned after a binding and its domain fact commit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    revision: SecretRevision


class SecretOperationResult(Protocol):
    @property
    def revision(self) -> SecretRevision | None: ...

    @property
    def binding(self) -> SecretBindingKey: ...


class SecretOperationPort(Protocol):
    def receipt(self, command_id: CommandId) -> SecretOperationReceipt | None: ...

    def verify_issued_receipt(self, receipt: SecretOperationReceipt) -> bool: ...

    def set_generated(
        self, command_id: CommandId, binding: SecretBindingKey
    ) -> SecretOperationResult: ...

    def set(
        self,
        command_id: CommandId,
        binding: SecretBindingKey,
        plaintext: str,
    ) -> SecretOperationResult: ...

    def set_batch(
        self,
        command_id: CommandId,
        fields: tuple[tuple[SecretBindingKey, str], ...],
    ) -> tuple[SecretOperationResult, ...]: ...

    def remove(
        self,
        command_id: CommandId,
        binding: SecretBindingKey,
    ) -> SecretOperationResult: ...

    def resolve(
        self,
        binding: SecretBindingKey,
        revision: SecretRevision,
    ) -> str | None: ...

    def mark_committed(self, command_id: CommandId) -> SecretOperationResult: ...


def effective_secret_bindings(
    configuration: ResolvedContext,
) -> dict[str, tuple[SecretBindingKey, SecretRevision]]:
    """Project the one resolved Context decision into exact secret-store addresses."""
    return {
        str(selected.name): (
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=selected.origin.context_id,
                name=str(selected.name),
            ),
            selected.binding.revision,
        )
        for selected in configuration.secrets
        if selected.binding is not None
    }


def resolve_context_secrets(
    *,
    backend: SecretOperationPort,
    configuration: ResolvedContext,
    names: frozenset[str],
) -> dict[str, str]:
    """Resolve only exact admitted revisions; absence never falls through to Instance."""
    bindings = effective_secret_bindings(configuration)
    values: dict[str, str] = {}
    for name in sorted(names):
        selected = bindings.get(name)
        if selected is None:
            continue
        address, revision = selected
        value = backend.resolve(address, revision)
        if value is None:
            raise RuntimeError(
                "Committed Context secret revision is unavailable; "
                f"name={name!r} context_id={address.owner_id!r} revision={revision!r}"
            )
        values[name] = value
    return values


def resolve_required_context_secret(
    *, backend: SecretOperationPort, configuration: ResolvedContext, name: str
) -> str:
    value = resolve_context_secrets(
        backend=backend, configuration=configuration, names=frozenset({name})
    ).get(name)
    if value is None:
        raise ValueError(f"Opaque secret has no effective Context binding: {name}")
    return value


@dataclass(frozen=True)
class RunSecretNameResolver:
    """Names available in this invocation's actual frozen configuration."""

    def __call__(self, *, activation: RunActivation) -> Mapping[str, OwnerScopeKind]:
        return {
            name: OwnerScopeKind.CONTEXT
            for name in effective_secret_bindings(activation.run.configuration)
        }


def resolve_inference_secrets(
    *,
    backend: SecretOperationPort,
    instance_state: InstanceState,
) -> dict[str, str]:
    """Resolve only model secrets referenced by committed instance settings."""

    bindings = {
        str(binding.name): binding.revision
        for binding in instance_state.settings.secret_bindings
    }
    referenced = frozenset(
        str(model.api_key_ref)
        for model in instance_state.settings.models
        if model.api_key_ref is not None
    )
    resolved: dict[str, str] = {}
    for name in sorted(referenced):
        revision = bindings.get(name)
        if revision is None:
            continue
        binding = SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id=str(LOCAL_INSTANCE_ID),
            name=name,
        )
        value = backend.resolve(binding, revision)
        if value is None:
            raise RuntimeError(
                "resolve_inference_secrets: committed model secret binding does not "
                f"resolve; name={name!r} revision={revision!r}"
            )
        resolved[name] = value
    return resolved


__all__ = [
    "CommittedSecretBinding",
    "RunSecretNameResolver",
    "SecretBindingKey",
    "SecretBindingOwnerKind",
    "SecretOperationKind",
    "SecretOperationPort",
    "SecretOperationReceipt",
    "SecretOperationResult",
    "SecretOperationState",
    "effective_secret_bindings",
    "resolve_context_secrets",
    "resolve_inference_secrets",
    "resolve_required_context_secret",
]
