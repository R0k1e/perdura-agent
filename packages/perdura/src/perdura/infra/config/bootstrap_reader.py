"""Read FinalBootstrapConfig without mutating its source file."""

from __future__ import annotations

import types
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Union, get_args, get_origin

import yaml
from loguru import logger
from omegaconf import OmegaConf
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
)
from perdura.infra.config.paths import PerduraPaths, default_base_config_path
from perdura.kernel.config import SecurityConfig
from perdura.kernel.execution.profile_config import OTelConfig
from pydantic import BaseModel

_REMOVED_KEYS = (
    "strategy_kind",
    "provider_app_config",
    "runtime.syscall_limits",
    "runtime.execution.code_context_keep_steps",
    "runtime.execution.max_system_recovery_restarts",
    "runtime.execution.compute_stop_grace_seconds",
    "runtime.execution.cancellation_escalation_seconds",
    "runtime.security.variable_memory_estimate_max_depth",
    "runtime.security.variable_memory_estimate_max_nodes",
    "runtime.security.variable_memory_full_recompute_interval_steps",
    "runtime.security.step_timeout",
    "runtime.security.sandbox_zmq_hwm",
)

_EXECUTION_KEY_RENAMES = (
    ("max_steps_without_progress", "max_code_runs_without_progress"),
    ("step_settlement_timeout_seconds", "settlement_timeout_seconds"),
)


def _string_mapping(value: object, *, path: Path) -> dict[str, object]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(
            "read_final_bootstrap_config: expected a YAML mapping; "
            f"path={str(path)!r} value_type={type(value).__name__!r}"
        )
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(
                "read_final_bootstrap_config: configuration key must be a string; "
                f"path={str(path)!r} key={key!r}"
            )
        result[key] = item
    return result


def read_final_bootstrap_config(path: Path) -> FinalBootstrapConfig:
    """Validate one static config file with no repair, pruning, or writeback."""

    if not path.exists():
        raise ValueError(
            "bootstrap_reader.py:read_final_bootstrap_config: required runtime "
            "configuration file does not exist; "
            f"path={str(path)!r} required_field="
            "'runtime.execution.runtime_operation_timeout_seconds'"
        )
    unresolved = _unresolved_mapping(path)
    _validate_mapping_against_model(unresolved, model=FinalBootstrapConfig)
    return FinalBootstrapConfig.model_validate(_resolve_mapping(unresolved, path=path))


def _unresolved_mapping(path: Path) -> dict[str, object]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    mapping = _string_mapping(loaded, path=path)
    _normalize_execution_keys(mapping, path=path)
    _ignore_removed_keys(mapping, path=path)
    return mapping


def _rename_key(
    mapping: dict[str, object], *, old: str, new: str, prefix: str, path: Path
) -> None:
    if old not in mapping:
        return
    if new in mapping:
        raise ValueError(
            "read_final_bootstrap_config: conflicting configuration spellings; "
            f"path={str(path)!r} keys={prefix + '.' + old!r}, {prefix + '.' + new!r}"
        )
    mapping[new] = mapping.pop(old)


def _normalize_execution_keys(mapping: dict[str, object], *, path: Path) -> None:
    """Translate historical execution keys in each source before overlay merge."""
    runtime = mapping.get("runtime")
    if not isinstance(runtime, Mapping):
        return
    config = _string_mapping(runtime, path=path)
    _rename_key(
        config, old="step_execution", new="execution", prefix="runtime", path=path
    )
    execution = config.get("execution")
    if isinstance(execution, Mapping):
        settings = _string_mapping(execution, path=path)
        for old, new in _EXECUTION_KEY_RENAMES:
            _rename_key(
                settings, old=old, new=new, prefix="runtime.execution", path=path
            )
        config["execution"] = settings
    mapping["runtime"] = config


def _ignore_removed_keys(mapping: dict[str, object], *, path: Path) -> None:
    """Accept a key an earlier version read, and say it no longer does anything."""

    ignored: list[str] = []
    for dotted in _REMOVED_KEYS:
        *parents, key = dotted.split(".")
        section: dict[str, object] = mapping
        for parent in parents:
            child = section.get(parent)
            if not isinstance(child, Mapping):
                break
            copied = _string_mapping(child, path=path)
            section[parent] = copied
            section = copied
        else:
            if key in section:
                del section[key]
                ignored.append(dotted)
    if ignored:
        logger.warning(
            "bootstrap_reader: ignoring configuration keys that are no longer "
            "used; path={!r} keys={!r}",
            str(path),
            tuple(ignored),
        )


def _references_old_execution_key(value: object) -> bool:
    if isinstance(value, str):
        return "${" in value and (
            "step_execution" in value
            or any(old in value for old, _ in _EXECUTION_KEY_RENAMES)
        )
    if isinstance(value, Mapping):
        return any(_references_old_execution_key(item) for item in value.values())
    if isinstance(value, list):
        return any(_references_old_execution_key(item) for item in value)
    return False


def _resolve_mapping(value: Mapping[str, object], *, path: Path) -> dict[str, object]:
    source = dict(value)
    runtime = source.get("runtime")
    if not _references_old_execution_key(source) or not isinstance(runtime, Mapping):
        resolved = OmegaConf.to_container(OmegaConf.create(source), resolve=True)
        return _string_mapping(resolved, path=path)

    # The keys themselves have already been normalized and shape-checked. Let
    # OmegaConf resolve old path references against the same canonical values,
    # including relative and bracketed references, only in this read view.
    runtime_view = _string_mapping(runtime, path=path)
    execution = runtime_view.get("execution")
    if isinstance(execution, Mapping):
        execution_view = _string_mapping(execution, path=path)
        for old, new in _EXECUTION_KEY_RENAMES:
            if new in execution_view:
                execution_view[old] = f"${{runtime.execution.{new}}}"
        runtime_view["execution"] = execution_view
    if "execution" in runtime_view:
        runtime_view["step_execution"] = "${runtime.execution}"
    source["runtime"] = runtime_view

    resolved = OmegaConf.to_container(OmegaConf.create(source), resolve=True)
    mapping = _string_mapping(resolved, path=path)
    runtime_config = _string_mapping(mapping["runtime"], path=path)
    runtime_config.pop("step_execution", None)
    execution_config = runtime_config.get("execution")
    if isinstance(execution_config, Mapping):
        canonical = _string_mapping(execution_config, path=path)
        for old, _ in _EXECUTION_KEY_RENAMES:
            canonical.pop(old, None)
        runtime_config["execution"] = canonical
    mapping["runtime"] = runtime_config
    return mapping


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


def _validate_mapping_against_model(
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
            _validate_mapping_against_model(item, model=nested_model, prefix=path)
            continue
        origin = get_origin(annotation)
        if origin in (dict, Mapping):
            arguments = get_args(annotation)
            value_annotation = arguments[1] if len(arguments) == 2 else object
            value_model = _model_type(value_annotation)
            if value_model is None or not isinstance(item, Mapping):
                continue
            for map_key, map_value in item.items():
                _validate_mapping_against_model(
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
            _validate_mapping_against_model(
                sequence_item,
                model=item_model,
                prefix=(*path, str(index)),
            )


def _first_unknown_leaf_path(path: tuple[str, ...], value: object) -> str:
    if not isinstance(value, Mapping) or not value:
        return ".".join(path)
    first_key, first_value = sorted(value.items(), key=lambda item: str(item[0]))[0]
    return _first_unknown_leaf_path((*path, str(first_key)), first_value)


def read_merged_final_bootstrap_config(
    base_path: Path,
    overlay_path: Path,
) -> FinalBootstrapConfig:
    """Read and validate one immutable base plus optional instance overlay."""

    base_mapping = _unresolved_mapping(base_path)
    overlay_mapping = _unresolved_mapping(overlay_path) if overlay_path.exists() else {}
    unresolved_merged = OmegaConf.to_container(
        OmegaConf.merge(
            OmegaConf.create(base_mapping),
            OmegaConf.create(overlay_mapping),
        ),
        resolve=False,
    )
    unresolved_mapping = _string_mapping(unresolved_merged, path=overlay_path)
    _validate_mapping_against_model(unresolved_mapping, model=FinalBootstrapConfig)
    merged_mapping = _resolve_mapping(unresolved_mapping, path=overlay_path)
    return FinalBootstrapConfig.model_validate(merged_mapping)


def resolve_final_bootstrap_config(
    config: BaseModel | None,
    *,
    paths: PerduraPaths,
) -> FinalBootstrapConfig:
    """Resolve the supported composition inputs into one immutable config."""

    if config is None:
        return read_merged_final_bootstrap_config(
            default_base_config_path(),
            paths.config_path,
        )
    if isinstance(config, FinalBootstrapConfig):
        return config
    raise TypeError(
        "resolve_final_bootstrap_config: unsupported configuration model; "
        f"actual={type(config).__module__}.{type(config).__qualname__} "
        "expected=FinalBootstrapConfig|None"
    )


def project_runtime_host_config(
    bootstrap: FinalBootstrapConfig,
) -> tuple[OTelConfig, SecurityConfig]:
    """Project persisted configuration to runtime mechanism models."""

    return (
        OTelConfig.model_validate(bootstrap.otel.model_dump(mode="python")),
        SecurityConfig.model_validate(
            bootstrap.runtime.security.model_dump(mode="python")
        ),
    )


__all__ = [
    "project_runtime_host_config",
    "read_final_bootstrap_config",
    "read_merged_final_bootstrap_config",
    "resolve_final_bootstrap_config",
]
