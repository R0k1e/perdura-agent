"""Frozen Instance Plugin Catalog and binding state."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Self

from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmission
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_catalog import (
    PluginCatalogPackage,
    RefusedPluginCatalogPackage,
)
from perdura.kernel.plugin_activation import (
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    MessageId,
    PluginName,
    PluginVersion,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

_PLUGIN_NAMESPACE_SEGMENT = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")


class InstancePluginSelectionSlot(StrEnum):
    MEMORY = "memory"


class InstancePluginConfiguration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    config: ValidatedPluginConfig
    credential_admissions: tuple[MessagingCredentialAdmission, ...] = ()
    configuration_message_id: MessageId


class RefusedInstancePluginConfiguration(BaseModel):
    """A saved configuration the bound Builtin does not accept.

    It keeps what the person set exactly as it was saved. Nothing runs with it:
    the Plugin is shown as needing configuration with the refusal, until it is
    configured again or a later release accepts the saved values.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    config: ValidatedPluginConfig
    credential_admissions: tuple[MessagingCredentialAdmission, ...] = ()
    configuration_message_id: MessageId
    refusal: str = Field(min_length=1)


StoredInstancePluginConfiguration = Annotated[
    InstancePluginConfiguration | RefusedInstancePluginConfiguration,
    Field(union_mode="left_to_right"),
]


class InstancePluginSelection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    slot: InstancePluginSelectionSlot
    name: PluginName
    selection_message_id: MessageId


class InstancePluginActivation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    activation: PluginActivationRecord


class InstancePluginState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    packages: tuple[PluginCatalogPackage, ...] = ()
    # Stored packages whose manifest the running build rejects. They share the
    # Catalog's identities and are only listed and removable.
    refused_packages: tuple[RefusedPluginCatalogPackage, ...] = ()
    bindings: tuple[PluginBinding, ...] = ()
    configurations: tuple[InstancePluginConfiguration, ...] = ()
    refused_configurations: tuple[RefusedInstancePluginConfiguration, ...] = ()
    selections: tuple[InstancePluginSelection, ...] = ()
    activations: tuple[InstancePluginActivation, ...] = ()

    @model_validator(mode="after")
    def _validate_state(self) -> Self:
        stored = (*self.packages, *self.refused_packages)
        package_keys = tuple((item.name, item.version) for item in stored)
        if len(package_keys) != len(frozenset(package_keys)):
            raise ValueError("InstancePluginState requires unique Catalog keys")
        package_ids = tuple(item.package_id for item in stored)
        if len(package_ids) != len(frozenset(package_ids)):
            raise ValueError("InstancePluginState requires unique package ResourceIds")
        binding_names = tuple(item.name for item in self.bindings)
        if len(binding_names) != len(frozenset(binding_names)):
            raise ValueError(
                "InstancePluginState requires one Backend binding per name"
            )
        config_names = tuple(
            item.name for item in (*self.configurations, *self.refused_configurations)
        )
        if len(config_names) != len(frozenset(config_names)):
            raise ValueError("InstancePluginState requires one config per PluginName")
        slots = tuple(selection.slot for selection in self.selections)
        if len(slots) != len(frozenset(slots)):
            raise ValueError(
                "InstancePluginState requires one Plugin per selection slot"
            )
        if any(selection.name not in binding_names for selection in self.selections):
            raise ValueError("InstancePluginState selected Plugins must be bound")
        activation_names = tuple(item.name for item in self.activations)
        if len(activation_names) != len(frozenset(activation_names)):
            raise ValueError("InstancePluginState requires one activation per name")
        for config in self.configurations:
            binding = self.binding(config.name)
            if (
                binding is None
                or config.config.content_digest != binding.content_digest
            ):
                raise ValueError(
                    "InstancePluginState config must match the exact bound package"
                )
        if any(
            refused.name not in binding_names for refused in self.refused_configurations
        ):
            raise ValueError(
                "InstancePluginState refused configurations must name a bound Plugin"
            )
        self._validate_definition_versions()
        return self

    def package(
        self, name: PluginName, version: PluginVersion
    ) -> PluginCatalogPackage | None:
        return next(
            (
                package
                for package in self.packages
                if package.name == name and package.version == version
            ),
            None,
        )

    def refused_package(
        self, name: PluginName, version: PluginVersion
    ) -> RefusedPluginCatalogPackage | None:
        return next(
            (
                package
                for package in self.refused_packages
                if package.name == name and package.version == version
            ),
            None,
        )

    def holds_package(self, name: PluginName, version: PluginVersion) -> bool:
        """Whether one exact version was admitted, rather than shipped."""

        return (
            self.package(name, version) is not None
            or self.refused_package(name, version) is not None
        )

    def resolves_to_no_package(
        self,
        name: PluginName,
        version: PluginVersion,
        *,
        builtin_names: frozenset[PluginName],
    ) -> bool:
        """Whether nothing in the running Host answers this pin.

        Catalog removal is refused while a binding holds a package, so a pinned
        name no shipped Builtin and no stored package answers was a Builtin the
        running Host no longer ships. A pin to a refused package is never loaded.
        """

        if name in builtin_names:
            return False
        if self.refused_package(name, version) is not None:
            return True
        return not any(
            package.name == name for package in (*self.packages, *self.refused_packages)
        )

    def binding(self, name: PluginName) -> PluginBinding | None:
        return next((item for item in self.bindings if item.name == name), None)

    def config_for(self, name: PluginName) -> ValidatedPluginConfig | None:
        record = next(
            (config for config in self.configurations if config.name == name), None
        )
        return record.config if record is not None else None

    def refused_configuration(
        self, name: PluginName
    ) -> RefusedInstancePluginConfiguration | None:
        return next(
            (item for item in self.refused_configurations if item.name == name), None
        )

    def stored_configuration(
        self, name: PluginName
    ) -> InstancePluginConfiguration | RefusedInstancePluginConfiguration | None:
        """What was saved for one Plugin, whether or not its binding accepts it."""

        return next(
            (item for item in self.configurations if item.name == name),
            self.refused_configuration(name),
        )

    def activation(self, name: PluginName) -> PluginActivationRecord | None:
        record = next((item for item in self.activations if item.name == name), None)
        return record.activation if record is not None else None

    def activation_target(self, name: PluginName) -> PluginActivationTarget | None:
        binding = self.binding(name)
        if binding is None:
            return None
        configuration = next(
            (item for item in self.configurations if item.name == name),
            None,
        )
        configuration_ids = (
            () if configuration is None else (configuration.configuration_message_id,)
        )
        return PluginActivationTarget(
            binding_message_id=binding.binding_message_id,
            configuration_message_ids=configuration_ids,
        )

    def _validate_definition_versions(self) -> None:
        versions_by_name: dict[MessageName, set[int]] = {}
        for package in self.packages:
            for definition in package.manifest.definitions:
                versions_by_name.setdefault(definition.name, set()).add(
                    int(definition.schema_version)
                )
        for name, version_set in versions_by_name.items():
            actual = tuple(sorted(version_set))
            expected = tuple(range(1, max(version_set) + 1))
            if actual != expected:
                raise ValueError(
                    "InstancePluginState definition versions must be contiguous; "
                    f"name={name!r} expected={expected!r} actual={actual!r}"
                )


def validate_plugin_namespace_segment(name: PluginName) -> None:
    if _PLUGIN_NAMESPACE_SEGMENT.fullmatch(str(name)) is None:
        raise ValueError(
            f"PluginName must be one canonical Message namespace segment; name={name!r}"
        )


__all__ = [
    "InstancePluginActivation",
    "InstancePluginConfiguration",
    "InstancePluginSelection",
    "InstancePluginSelectionSlot",
    "InstancePluginState",
    "RefusedInstancePluginConfiguration",
    "StoredInstancePluginConfiguration",
    "validate_plugin_namespace_segment",
]
