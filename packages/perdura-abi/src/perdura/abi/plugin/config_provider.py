from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.abi.json import JsonObject
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigCredentialReference,
    PluginConfigEditorKind,
    PluginConfigInheritanceUnit,
    PluginConfigNormalization,
    PluginConfigOperatorOwnedField,
    PluginConfigSnapshot,
    PluginConfigState,
    RegisteredPluginConfigProvider,
)
from perdura.abi.plugin.configuration_port import PluginConfigService
from perdura.abi.plugin.manifest import PluginConfigSpec, PluginManifest
from perdura.abi.plugin.security import OpaqueSecretRef
from pydantic import BaseModel, ConfigDict, TypeAdapter, field_validator

_JSON_OBJECT = TypeAdapter(JsonObject)


class ProviderAppConfigDefinition(BaseModel):
    """The configuration payload of one Provider, as a package of v0.1.4 states it.

    No Host interface takes one; a package declares its configuration with its
    config surface.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    provider_id: str
    payload_model: type[BaseModel]
    static_paths: tuple[str, ...]
    secret_paths: tuple[str, ...]

    @field_validator("provider_id")
    @classmethod
    def _validate_provider_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized or "." in normalized:
            raise ValueError(
                "ProviderAppConfigDefinition.provider_id: expected one non-empty "
                f"path segment; received provider_id={value!r}"
            )
        return normalized


@dataclass(frozen=True)
class PluginConfigProvider(RegisteredPluginConfigProvider):
    @property
    def editor_kind(self) -> PluginConfigEditorKind:
        return PluginConfigEditorKind.GENERIC

    def inheritance_units(self) -> tuple[PluginConfigInheritanceUnit, ...]:
        """Flat fields by default: the scope that sets one replaces it."""

        return ()

    def operator_owned_fields(self) -> tuple[PluginConfigOperatorOwnedField, ...]:
        """No field by default: ordinary configuration carries no authority.

        A provider whose configuration decides what a permission decision
        resolves to overrides this and names those fields.
        """

        return ()

    def credential_fields(self) -> tuple[PluginConfigCredentialField, ...]:
        """No field by default: every value that is not a secret reference is read.

        A provider whose configuration carries a credential as a plain value
        overrides this and names where.
        """

        return ()

    def apply_credential_references(
        self,
        *,
        payload: JsonObject,
        references: tuple[PluginConfigCredentialReference, ...],
    ) -> JsonObject:
        """Name each persisted credential where this package's shape expects it.

        A flat payload names it at the field itself; an editor with a structured
        shape overrides this to place it inside the entry it belongs to.
        """

        named = dict(payload)
        for reference in references:
            named[reference.field_name] = OpaqueSecretRef(
                name=reference.secret_name
            ).model_dump(mode="json")
        return _JSON_OBJECT.validate_python(named)

    def snapshot(
        self,
        *,
        manifest: PluginManifest,
        service: PluginConfigService,
        gateway_connections: tuple[dict[str, object], ...] = (),
    ) -> PluginConfigSnapshot:
        stored_values = service.read_plugin_config_payload(manifest.name)
        del gateway_connections
        config_state = self.config_state(
            manifest=manifest,
            stored_values=stored_values,
            service=service,
        )
        return PluginConfigSnapshot(
            plugin_name=manifest.name,
            values=self.read_values(
                manifest=manifest,
                stored_values=stored_values,
                service=service,
            ),
            config_schema=self.config_schema(manifest=manifest),
            config_state=config_state,
        )

    def config_schema(
        self,
        *,
        manifest: PluginManifest,
    ) -> PluginConfigSpec:
        return manifest.config

    def read_values(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        service: PluginConfigService,
    ) -> dict[str, object]:
        return dict(stored_values)

    def config_state(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        service: PluginConfigService,
    ) -> PluginConfigState:
        missing = tuple(
            field.name
            for field in manifest.config.required
            if not service.secret_configured(field.name)
        )
        if not manifest.config.required:
            return PluginConfigState.NOT_REQUIRED
        return PluginConfigState.READY if not missing else PluginConfigState.REQUIRED

    def normalize(
        self,
        *,
        manifest: PluginManifest,
        values: Mapping[str, object],
    ) -> PluginConfigNormalization:
        allowed_names = {field.name for field in manifest.config.required}.union(
            field.name for field in manifest.config.optional
        )
        unknown_names = tuple(sorted(set(values).difference(allowed_names)))
        if unknown_names:
            raise ValueError(f"Unknown plugin config fields: {unknown_names!r}")
        return PluginConfigNormalization.model_validate({"payload": dict(values)})


__all__ = [
    "PluginConfigProvider",
    "ProviderAppConfigDefinition",
]
