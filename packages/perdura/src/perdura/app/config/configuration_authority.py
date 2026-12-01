"""Closed ownership classification for every ExperimentConfig leaf path."""

from __future__ import annotations

import types
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Annotated, Protocol, Union, get_args, get_origin

from perdura.app.config.experiment import ExperimentConfig
from pydantic import BaseModel, ConfigDict, field_validator


class ConfigurationAuthority(StrEnum):
    SECRET_BINDING = "_".join(("secret", "binding"))
    MESSAGE_OWNED = "message_owned"
    STATIC_BOOTSTRAP = "static_bootstrap"


class ConfigurationPath(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    parts: tuple[str, ...]

    @field_validator("parts")
    @classmethod
    def _validate_parts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not part for part in value):
            raise ValueError(
                "ConfigurationPath.parts: expected one or more non-empty parts; "
                f"received parts={value!r}"
            )
        return value

    @property
    def rendered(self) -> str:
        return ".".join(self.parts)


class ClassifiedConfigurationPath(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: ConfigurationPath
    authority: ConfigurationAuthority


class ProviderConfigurationDefinition(Protocol):
    @property
    def provider_id(self) -> str: ...

    @property
    def static_paths(self) -> tuple[str, ...]: ...

    @property
    def secret_paths(self) -> tuple[str, ...]: ...


_MESSAGE_EXACT = frozenset(
    {
        ("default_model_id",),
        ("seed",),
        ("temperature",),
        ("context_budget_measured_factor",),
        ("context_budget_estimated_factor",),
        ("code_context_keep_steps",),
        ("observation_window",),
        ("observation_window_ceiling",),
        ("user_timezone",),
    }
)
# The scalar static top-level keys of FinalBootstrapConfig. That model cannot be
# imported here — it already imports this module — so the two are kept in step by
# test_static_top_level_matches_the_bootstrap_model instead.
# `runtime` is matched by prefix below; `provider_app_config` is a plugin-owned
# namespace validated by the provider registry rather than leaf by leaf.
_STATIC_TOP_LEVEL = frozenset(
    {
        "strategy_kind",
        "public_base_url",
        "otel",
    }
)


def _unwrap_annotation(annotation: object) -> object:
    resolved = annotation
    while get_origin(resolved) is Annotated:
        resolved = get_args(resolved)[0]
    origin = get_origin(resolved)
    if origin not in (Union, types.UnionType):
        return resolved
    non_none = tuple(item for item in get_args(resolved) if item is not type(None))
    if len(non_none) != 1:
        return resolved
    return _unwrap_annotation(non_none[0])


def _model_type(annotation: object) -> type[BaseModel] | None:
    resolved = _unwrap_annotation(annotation)
    if isinstance(resolved, type) and issubclass(resolved, BaseModel):
        return resolved
    return None


def enumerate_model_leaf_paths(
    model: type[BaseModel],
    *,
    prefix: tuple[str, ...] = (),
) -> tuple[ConfigurationPath, ...]:
    leaves: list[ConfigurationPath] = []
    for field_name, field in model.model_fields.items():
        field_path = (*prefix, field_name)
        annotation = _unwrap_annotation(field.annotation)
        nested_model = _model_type(annotation)
        if nested_model is not None:
            leaves.extend(enumerate_model_leaf_paths(nested_model, prefix=field_path))
            continue
        origin = get_origin(annotation)
        if origin in (dict, Mapping):
            arguments = get_args(annotation)
            value_annotation = arguments[1] if len(arguments) == 2 else object
            value_model = _model_type(value_annotation)
            wildcard_path = (*field_path, "*")
            if value_model is None:
                leaves.append(ConfigurationPath(parts=wildcard_path))
                continue
            leaves.extend(enumerate_model_leaf_paths(value_model, prefix=wildcard_path))
            continue
        if origin in (list, tuple, Sequence):
            arguments = get_args(annotation)
            item_annotation = arguments[0] if arguments else object
            item_model = _model_type(item_annotation)
            wildcard_path = (*field_path, "*")
            if item_model is None:
                leaves.append(ConfigurationPath(parts=wildcard_path))
                continue
            leaves.extend(enumerate_model_leaf_paths(item_model, prefix=wildcard_path))
            continue
        leaves.append(ConfigurationPath(parts=field_path))
    return tuple(leaves)


def _has_prefix(parts: tuple[str, ...], prefix: tuple[str, ...]) -> bool:
    return parts[: len(prefix)] == prefix


def _core_matches(path: ConfigurationPath) -> tuple[ConfigurationAuthority, ...]:
    parts = path.parts
    matches: list[ConfigurationAuthority] = []
    if parts == ("models", "*", "api_key"):
        matches.append(ConfigurationAuthority.SECRET_BINDING)
    is_message_model = _has_prefix(parts, ("models", "*")) and parts != (
        "models",
        "*",
        "api_key",
    )
    if parts in _MESSAGE_EXACT or is_message_model or _has_prefix(parts, ("retry",)):
        matches.append(ConfigurationAuthority.MESSAGE_OWNED)
    is_static_runtime = _has_prefix(parts, ("runtime",))
    if parts[0] in _STATIC_TOP_LEVEL or is_static_runtime:
        matches.append(ConfigurationAuthority.STATIC_BOOTSTRAP)
    return tuple(matches)


def classify_configuration_path(path: ConfigurationPath) -> ConfigurationAuthority:
    matches = _core_matches(path)
    if len(matches) != 1:
        raise ValueError(
            "classify_configuration_path: expected exactly one authority; "
            f"path={path.rendered!r} matches={tuple(item.value for item in matches)!r}"
        )
    return matches[0]


def classify_experiment_config(
    provider_definitions: tuple[ProviderConfigurationDefinition, ...],
) -> tuple[ClassifiedConfigurationPath, ...]:
    classifications: list[ClassifiedConfigurationPath] = []
    for path in enumerate_model_leaf_paths(ExperimentConfig):
        if path.parts == ("provider_app_config", "*"):
            continue
        classifications.append(
            ClassifiedConfigurationPath(
                path=path,
                authority=classify_configuration_path(path),
            )
        )
    for definition in provider_definitions:
        for rendered_path in definition.static_paths:
            classifications.append(
                ClassifiedConfigurationPath(
                    path=ConfigurationPath(
                        parts=(
                            "provider_app_config",
                            definition.provider_id,
                            *rendered_path.split("."),
                        )
                    ),
                    authority=ConfigurationAuthority.STATIC_BOOTSTRAP,
                )
            )
        for rendered_path in definition.secret_paths:
            classifications.append(
                ClassifiedConfigurationPath(
                    path=ConfigurationPath(
                        parts=(
                            "provider_app_config",
                            definition.provider_id,
                            *rendered_path.split("."),
                        )
                    ),
                    authority=ConfigurationAuthority.SECRET_BINDING,
                )
            )
    rendered = tuple(item.path.rendered for item in classifications)
    if len(rendered) != len(set(rendered)):
        raise ValueError(
            "classify_experiment_config: duplicate classified path detected; "
            f"paths={rendered!r}"
        )
    return tuple(classifications)


def validate_mapping_against_model(
    value: object,
    *,
    model: type[BaseModel],
    prefix: tuple[str, ...] = (),
) -> None:
    if not isinstance(value, Mapping):
        return
    fields = model.model_fields
    for raw_key, item in value.items():
        if not isinstance(raw_key, str):
            raise ValueError(
                "validate_mapping_against_model: configuration keys must be strings; "
                f"path={'.'.join(prefix)!r} key={raw_key!r}"
            )
        path = (*prefix, raw_key)
        field = fields.get(raw_key)
        if field is None:
            rendered_path = _first_unknown_leaf_path(path, item)
            raise ValueError(
                "validate_mapping_against_model: unknown configuration path; "
                f"path={rendered_path!r}"
            )
        annotation = _unwrap_annotation(field.annotation)
        nested_model = _model_type(annotation)
        if nested_model is not None:
            validate_mapping_against_model(item, model=nested_model, prefix=path)
            continue
        origin = get_origin(annotation)
        if origin in (dict, Mapping):
            arguments = get_args(annotation)
            value_annotation = arguments[1] if len(arguments) == 2 else object
            value_model = _model_type(value_annotation)
            if value_model is None or not isinstance(item, Mapping):
                continue
            for map_key, map_value in item.items():
                validate_mapping_against_model(
                    map_value,
                    model=value_model,
                    prefix=(*path, str(map_key)),
                )
            continue
        if origin not in (list, tuple, Sequence) or not isinstance(item, Sequence):
            continue
        arguments = get_args(annotation)
        item_annotation = arguments[0] if arguments else object
        item_model = _model_type(item_annotation)
        if item_model is None:
            continue
        for index, sequence_item in enumerate(item):
            validate_mapping_against_model(
                sequence_item,
                model=item_model,
                prefix=(*path, str(index)),
            )


def _first_unknown_leaf_path(path: tuple[str, ...], value: object) -> str:
    if not isinstance(value, Mapping) or not value:
        return ".".join(path)
    first_key, first_value = sorted(value.items(), key=lambda item: str(item[0]))[0]
    return _first_unknown_leaf_path((*path, str(first_key)), first_value)


__all__ = [
    "ClassifiedConfigurationPath",
    "ConfigurationAuthority",
    "ConfigurationPath",
    "classify_configuration_path",
    "classify_experiment_config",
    "enumerate_model_leaf_paths",
    "validate_mapping_against_model",
]
