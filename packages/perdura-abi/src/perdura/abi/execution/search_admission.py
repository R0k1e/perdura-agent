"""Which service a search was admitted for, private to the Host.

It never belongs to a public Handle identity or an Agent projection. It holds
immutable references, no credential and no argument of the provider. The Host
builds it again from the current records whenever the search asks for its key,
and refuses the key when the two differ.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self

from perdura.abi.plugin.ownership import IMProfileOwner, PluginBinding
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequirement,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.primitive.identities import MessageId
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WEB_SEARCH_START = "web.search_start"


class SearchAdmissionKind(StrEnum):
    CONFIGURED_SERVICE = "configured_service"
    MODEL_SERVICE = "model_service"


class SearchImplementationPin(BaseModel):
    """The actual immutable package binding that supplied the implementation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: IMProfileOwner
    binding: PluginBinding
    # None names the fixed keyed adapter of the bound tool-web artifact.
    spec_name: str | None = Field(default=None, min_length=1)


class _SearchAdmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    service: ServicePermissionObject
    bindings: tuple[SecretBindingMetadata, ...]
    implementation: SearchImplementationPin

    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]:
        """The service and each secret it is asked with."""

        return tuple(
            PermissionRequirement(object=target, level=PermissionLevel.READ)
            for target in (
                self.service,
                *(
                    secret_binding_object(self.service.instance_id, binding)
                    for binding in self.bindings
                ),
            )
        )

    @property
    def disclosure(self) -> PermissionDisclosureContext:
        return PUBLIC_PERMISSION_DISCLOSURE

    @field_validator("bindings")
    @classmethod
    def _unique_binding_names(
        cls, value: tuple[SecretBindingMetadata, ...]
    ) -> tuple[SecretBindingMetadata, ...]:
        names = tuple(binding.name for binding in value)
        if len(names) != len(frozenset(names)):
            raise ValueError("Search admission requires one exact binding per name")
        return value


class ConfiguredSearchAdmission(_SearchAdmission):
    kind: Literal[SearchAdmissionKind.CONFIGURED_SERVICE] = (
        SearchAdmissionKind.CONFIGURED_SERVICE
    )
    provider: WebSearchProvider

    @model_validator(mode="after")
    def _require_keyed_source(self) -> Self:
        if (
            self.provider is WebSearchProvider.PROVIDER
            or len(self.bindings) != 1
            or self.implementation.spec_name is not None
        ):
            raise ValueError("Configured search requires its fixed keyed adapter")
        return self


class ModelSearchAdmission(_SearchAdmission):
    kind: Literal[SearchAdmissionKind.MODEL_SERVICE] = SearchAdmissionKind.MODEL_SERVICE
    model_id: str = Field(min_length=1)
    definition_message_id: MessageId = Field(min_length=1)
    provider_name: str = Field(min_length=1)

    @property
    def disclosure(self) -> PermissionDisclosureContext:
        return PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id=self.model_id
        )

    @model_validator(mode="after")
    def _require_provider_source(self) -> Self:
        if self.implementation.spec_name is None:
            raise ValueError("Model search requires its actual provider registration")
        return self


SearchAdmission = Annotated[
    ConfiguredSearchAdmission | ModelSearchAdmission, Field(discriminator="kind")
]


__all__ = [
    "ConfiguredSearchAdmission",
    "ModelSearchAdmission",
    "SearchAdmission",
    "SearchAdmissionKind",
    "SearchImplementationPin",
]
