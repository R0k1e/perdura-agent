"""One pure Plugin configuration merge for typed owner lineages."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Self, TypeGuard

from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.plugin.configuration import (
    PluginConfigEntryRemoval,
    PluginConfigInheritanceUnit,
)
from perdura.primitive.identities import PluginContentDigest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)


class ValidatedPluginConfig(BaseModel):
    """Manifest-validated values anchored to exact bound package bytes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content_digest: PluginContentDigest
    values: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="validated-plugin-config"),
    ] = Field(default_factory=dict)
    removals: tuple[PluginConfigEntryRemoval, ...] = ()

    @field_validator("values")
    @classmethod
    def _require_mapping(cls, value: JsonValue) -> JsonValue:
        if not isinstance(value, dict):
            raise ValueError("ValidatedPluginConfig.values must be a mapping")
        return value

    @model_validator(mode="after")
    def _require_unique_removals(self) -> Self:
        keys = tuple((item.field_name, item.entry_key) for item in self.removals)
        if len(keys) != len(frozenset(keys)):
            raise ValueError(
                "ValidatedPluginConfig.removals: one scope states an entry does "
                f"not apply at most once; removals={keys!r}"
            )
        return self


@dataclass(frozen=True)
class PluginConfigurationLayer[OriginT]:
    origin: OriginT
    config: ValidatedPluginConfig


@dataclass(frozen=True)
class PluginConfigurationValueSource[OriginT]:
    field_name: str
    entry_key: str | None
    origin: OriginT


@dataclass(frozen=True)
class ResolvedPluginConfiguration[OriginT]:
    config: ValidatedPluginConfig | None
    value_sources: tuple[PluginConfigurationValueSource[OriginT], ...]


def resolve_plugin_configuration[OriginT](
    layers: tuple[PluginConfigurationLayer[OriginT], ...],
    *,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> ResolvedPluginConfiguration[OriginT]:
    identity_key_by_field = {
        unit.field_name: unit.identity_key for unit in inheritance_units
    }
    effective_values: dict[str, object] | None = None
    content_digest: PluginContentDigest | None = None
    sources: dict[tuple[str, str | None], OriginT] = {}
    for layer in layers:
        local_values = validate_plugin_config_payload(
            layer.config.values, plugin_name="effective", scope=str(layer.origin)
        )
        merged = (
            dict(local_values)
            if effective_values is None
            else _merge_values(
                effective_values,
                local_values,
                identity_key_by_field,
                origin=layer.origin,
            )
        )
        content_digest = layer.config.content_digest
        effective_values = _apply_removals(
            merged, layer.config.removals, inheritance_units
        )
        sources.update(
            _local_value_sources(
                local_values, identity_key_by_field, origin=layer.origin
            )
        )
        for removal in layer.config.removals:
            sources.pop((removal.field_name, removal.entry_key), None)
    return ResolvedPluginConfiguration(
        config=None
        if effective_values is None or content_digest is None
        else ValidatedPluginConfig(
            content_digest=content_digest,
            values=effective_values,
        ),
        value_sources=tuple(
            PluginConfigurationValueSource(
                field_name=field,
                entry_key=entry,
                origin=sources[(field, entry)],
            )
            for field, entry in sorted(
                sources, key=lambda address: (address[0], address[1] or "")
            )
        ),
    )


def validate_plugin_config_payload(
    value: object,
    *,
    plugin_name: str,
    scope: str,
) -> dict[str, object]:
    """Validate one committed Plugin configuration payload before binding."""

    if not isinstance(value, dict):
        raise TypeError(
            "validate_plugin_config_payload: committed Plugin configuration must "
            f"be an object; plugin_name={plugin_name!r} scope={scope!r} "
            f"actual_type={type(value).__qualname__!r}"
        )
    return {str(key): item for key, item in value.items()}


def is_string_keyed_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    """Report whether one decoded JSON value is an object with string keys."""

    if not isinstance(value, Mapping):
        return False
    return all(isinstance(key, str) for key in value)


def addressable_entries(
    value: object,
    *,
    field_name: str,
    identity_key: str,
    context: str,
) -> dict[str, object]:
    """Index one declared inheritance unit's entries by their identity.

    The editor that owns the shape declared that this field merges by identity.
    A payload that cannot be addressed by that identity has no meaning under
    that declaration -- neither the merge nor the record of which scope supplied
    an entry can be computed -- so it is refused rather than treated as an
    opaque value that happens to sit under a declared name.
    """

    if not isinstance(value, list):
        raise ValueError(
            "runtime_config_binding.addressable_entries: a declared inheritance "
            f"unit holds a list of entries; context={context!r} "
            f"field_name={field_name!r} identity_key={identity_key!r} "
            f"actual_type={type(value).__qualname__!r}"
        )
    indexed: dict[str, object] = {}
    for index, entry in enumerate(value):
        if not is_string_keyed_mapping(entry):
            raise ValueError(
                "runtime_config_binding.addressable_entries: every entry of a "
                f"declared inheritance unit is an object; context={context!r} "
                f"field_name={field_name!r} index={index} "
                f"actual_type={type(entry).__qualname__!r}"
            )
        identity = entry.get(identity_key)
        if not isinstance(identity, str) or not identity:
            raise ValueError(
                "runtime_config_binding.addressable_entries: every entry of a "
                "declared inheritance unit carries a non-empty identity; "
                f"context={context!r} field_name={field_name!r} index={index} "
                f"identity_key={identity_key!r} identity={identity!r}"
            )
        indexed[identity] = entry
    return indexed


def identity_key_for_removal(
    removal: PluginConfigEntryRemoval,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> str:
    """Resolve the declared identity key one removal is addressed under.

    The editor that owns the shape is the sole authority for what identifies an
    entry, so a removal naming a field no unit declares cannot be applied and is
    a contract violation rather than a value to guess at.
    """

    declared = tuple(
        unit.identity_key
        for unit in inheritance_units
        if unit.field_name == removal.field_name
    )
    if len(declared) != 1:
        raise ValueError(
            "runtime_config_binding.identity_key_for_removal: a removal must "
            "name a field its editor declared as an inheritance unit; "
            f"field_name={removal.field_name!r} entry_key={removal.entry_key!r} "
            f"declared_units={tuple(unit.field_name for unit in inheritance_units)!r} "
            f"matches={len(declared)}"
        )
    return declared[0]


def _local_value_sources[OriginT](
    local_values: dict[str, object],
    identity_key_by_field: dict[str, str],
    *,
    origin: OriginT,
) -> dict[tuple[str, str | None], OriginT]:
    """Address what one scope set itself, at the granularity its field merges."""

    supplied: dict[tuple[str, str | None], OriginT] = {}
    for field_name, value in local_values.items():
        identity_key = identity_key_by_field.get(field_name)
        if identity_key is None:
            supplied[(field_name, None)] = origin
            continue
        for entry_key in addressable_entries(
            value,
            field_name=field_name,
            identity_key=identity_key,
            context=f"{origin!s} scope local values",
        ):
            supplied[(field_name, entry_key)] = origin
    return supplied


def _merge_values[OriginT](
    parent_values: dict[str, object],
    local_values: dict[str, object],
    identity_key_by_field: dict[str, str],
    *,
    origin: OriginT,
) -> dict[str, object]:
    merged: dict[str, object] = {**parent_values, **local_values}
    for field_name, identity_key in identity_key_by_field.items():
        if field_name not in parent_values or field_name not in local_values:
            continue
        entries = {
            **addressable_entries(
                parent_values[field_name],
                field_name=field_name,
                identity_key=identity_key,
                context=f"scopes above {origin!s}",
            ),
            **addressable_entries(
                local_values[field_name],
                field_name=field_name,
                identity_key=identity_key,
                context=f"{origin!s} scope local values",
            ),
        }
        merged[field_name] = [entries[identity] for identity in sorted(entries)]
    return merged


def _apply_removals(
    values: dict[str, object],
    removals: tuple[PluginConfigEntryRemoval, ...],
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> dict[str, object]:
    """Drop each entry this scope stated does not apply to it."""

    if not removals:
        return values
    remaining = dict(values)
    for removal in removals:
        identity_key = identity_key_for_removal(removal, inheritance_units)
        entries = remaining.get(removal.field_name)
        if not isinstance(entries, list):
            continue
        remaining[removal.field_name] = [
            entry
            for entry in entries
            if not (
                is_string_keyed_mapping(entry)
                and entry.get(identity_key) == removal.entry_key
            )
        ]
    return remaining
