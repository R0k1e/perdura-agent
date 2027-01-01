"""Application contract for owner-scoped secret operations."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import (
    CommandId,
    SecretRevision,
)
from perdura.primitive.secret_identity import canonical_secret_name
from pydantic import BaseModel, ConfigDict, field_validator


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


class SecretOperationPort(Protocol):
    def set(
        self, command_id: CommandId, binding: SecretBindingKey, plaintext: str
    ) -> SecretRevision: ...

    def set_generated(
        self, command_id: CommandId, binding: SecretBindingKey
    ) -> SecretRevision: ...

    def resolve(
        self, binding: SecretBindingKey, revision: SecretRevision
    ) -> str | None:
        """The value, for a use that ``read_secrets`` or a worker thread runs."""
        ...

    def delete(self, binding: SecretBindingKey, revision: SecretRevision) -> None: ...

    def release(self, binding: SecretBindingKey, revision: SecretRevision) -> None:
        """End one use of a value; each ``set`` begins one. Never waits."""
        ...

    def leave(self, binding: SecretBindingKey, revision: SecretRevision) -> None:
        """Give a value that may be bound nowhere to the store's owner. Never waits."""
        ...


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


__all__ = [
    "SecretBindingKey",
    "SecretBindingOwnerKind",
    "SecretOperationPort",
    "effective_secret_bindings",
    "resolve_context_secrets",
]
