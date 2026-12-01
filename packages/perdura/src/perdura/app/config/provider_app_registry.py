"""Closed eager schemas for bootstrap provider application configuration."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import require_closed_frozen_model_type
from perdura.abi.plugin.config_provider import ProviderAppConfigDefinition
from perdura.app.config.configuration_authority import enumerate_model_leaf_paths
from pydantic import (
    BaseModel,
    ConfigDict,
    SerializeAsAny,
    ValidationError,
    field_validator,
)


class ProviderAppConfigEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str
    payload: SerializeAsAny[BaseModel]

    @field_validator("payload")
    @classmethod
    def _validate_payload(cls, value: BaseModel) -> BaseModel:
        model_config = value.__class__.model_config
        if model_config.get("frozen") is not True or model_config.get("extra") != (
            "forbid"
        ):
            raise ValueError(
                "ProviderAppConfigEntry.payload: expected an exact frozen "
                "extra-forbidden provider model; "
                f"payload_type={type(value).__name__!r}"
            )
        return value


def _json_value(value: object, *, path: str) -> JsonValue:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, list | tuple):
        return [
            _json_value(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    if isinstance(value, Mapping):
        result: JsonObject = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(
                    "ProviderAppConfigRegistry.validate: payload key must be a "
                    f"string; path={path!r} key={key!r}"
                )
            result[key] = _json_value(item, path=f"{path}.{key}")
        return result
    raise ValueError(
        "ProviderAppConfigRegistry.validate: payload is not JSON-compatible; "
        f"path={path!r} value_type={type(value).__name__!r}"
    )


class ProviderAppConfigRegistry:
    def __init__(self) -> None:
        self._definitions: dict[str, ProviderAppConfigDefinition] = {}
        self._closed = False

    @property
    def definitions(self) -> tuple[ProviderAppConfigDefinition, ...]:
        if not self._closed:
            raise ValueError(
                "ProviderAppConfigRegistry.definitions: registry must be closed"
            )
        return tuple(self._definitions[key] for key in sorted(self._definitions))

    def register(self, definition: ProviderAppConfigDefinition) -> None:
        if self._closed:
            raise ValueError(
                "ProviderAppConfigRegistry.register: registry is already closed"
            )
        if definition.provider_id in self._definitions:
            raise ValueError(
                "ProviderAppConfigRegistry.register: duplicate provider definition; "
                f"provider_id={definition.provider_id!r}"
            )
        require_closed_frozen_model_type(
            definition.payload_model,
            location=(
                "ProviderAppConfigRegistry.register"
                f"[{definition.provider_id}].payload_model"
            ),
        )
        schema_paths = {
            path.rendered
            for path in enumerate_model_leaf_paths(definition.payload_model)
        }
        static_paths = set(definition.static_paths)
        secret_paths = set(definition.secret_paths)
        overlaps = static_paths & secret_paths
        unmatched: list[str] = []
        multiply_matched: list[str] = []
        for schema_path in schema_paths:
            matches = tuple(
                declared
                for declared in (*static_paths, *secret_paths)
                if schema_path == declared or schema_path.startswith(f"{declared}.")
            )
            if not matches:
                unmatched.append(schema_path)
            if len(matches) > 1:
                multiply_matched.append(schema_path)
        if overlaps or unmatched or multiply_matched:
            raise ValueError(
                "ProviderAppConfigRegistry.register: every provider field must match "
                "exactly one static or secret authority; "
                f"provider_id={definition.provider_id!r} schema_paths={tuple(sorted(schema_paths))!r} "
                f"unmatched={tuple(sorted(unmatched))!r} "
                f"multiply_matched={tuple(sorted(multiply_matched))!r} "
                f"overlaps={tuple(sorted(overlaps))!r}"
            )
        self._definitions[definition.provider_id] = definition

    def close(self) -> None:
        self._closed = True

    def validate(self, value: object) -> tuple[ProviderAppConfigEntry, ...]:
        if not self._closed:
            raise ValueError(
                "ProviderAppConfigRegistry.validate: registry must be closed"
            )
        if not isinstance(value, Mapping):
            raise ValueError(
                "ProviderAppConfigRegistry.validate: expected provider mapping; "
                f"received value_type={type(value).__name__!r}"
            )
        entries: list[ProviderAppConfigEntry] = []
        for raw_provider_id, raw_payload in sorted(
            value.items(),
            key=lambda item: str(item[0]),
        ):
            if not isinstance(raw_provider_id, str):
                raise ValueError(
                    "ProviderAppConfigRegistry.validate: provider id must be a string; "
                    f"provider_id={raw_provider_id!r}"
                )
            definition = self._definitions.get(raw_provider_id)
            if definition is None:
                raise ValueError(
                    "ProviderAppConfigRegistry.validate: unknown provider; "
                    f"provider_id={raw_provider_id!r} available={tuple(sorted(self._definitions))!r}"
                )
            try:
                validated = definition.payload_model.model_validate(raw_payload)
            except ValidationError as error:
                raise ValueError(
                    "ProviderAppConfigRegistry.validate: invalid provider payload; "
                    f"provider_id={raw_provider_id!r} errors={error.errors()!r}"
                ) from error
            dumped = _json_value(
                validated.model_dump(mode="json"),
                path=f"provider_app_config.{raw_provider_id}",
            )
            if not isinstance(dumped, dict):
                raise ValueError(
                    "ProviderAppConfigRegistry.validate: provider schema did not dump "
                    f"to an object; provider_id={raw_provider_id!r}"
                )
            entries.append(
                ProviderAppConfigEntry(
                    provider_id=raw_provider_id,
                    payload=validated,
                )
            )
        return tuple(entries)


__all__ = [
    "ProviderAppConfigEntry",
    "ProviderAppConfigRegistry",
]
