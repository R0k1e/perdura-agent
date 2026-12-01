"""Private Host materialization of exact opaque binding lifetimes."""

from dataclasses import dataclass, field
from typing import Self

from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    ServicePermissionObject,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from pydantic import BaseModel, ConfigDict, model_validator


class SecretMaterializationRequest(BaseModel):
    """Select bindings and an optional account; neither is admission proof.

    The Host verifies both against actual current records before consulting
    the sole permission resolver. This request is an internal effect port,
    never an Agent-visible syscall or a plaintext export operation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    bindings: tuple[SecretBindingMetadata, ...]
    account: MessagingAccountPermissionObject | None = None
    service: ServicePermissionObject | None = None

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        if self.account is not None and self.service is not None:
            raise ValueError("Secret use has one actual account or service purpose")
        names = tuple(binding.name for binding in self.bindings)
        if len(names) != len(set(names)):
            raise ValueError(
                "Secret materialization requires one exact binding per name"
            )
        return self


@dataclass(frozen=True, repr=False)
class MaterializedSecretBinding:
    """One exact value held only inside the Host effect that requested it."""

    binding: SecretBindingMetadata
    value: str = field(repr=False)


@dataclass(frozen=True, repr=False)
class MaterializedSecretBindings:
    bindings: tuple[MaterializedSecretBinding, ...]

    def resolve(self, name: str) -> str | None:
        selected = next(
            (item for item in self.bindings if item.binding.name == name), None
        )
        return None if selected is None else selected.value

    def binding_metadata(self, name: str) -> SecretBindingMetadata | None:
        selected = next(
            (item for item in self.bindings if item.binding.name == name), None
        )
        return None if selected is None else selected.binding


__all__ = [
    "MaterializedSecretBinding",
    "MaterializedSecretBindings",
    "SecretMaterializationRequest",
]
