"""Read FinalBootstrapConfig without mutating its source file."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import yaml
from omegaconf import OmegaConf
from perdura.app.config.configuration_authority import validate_mapping_against_model
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
)
from perdura.app.config.provider_app_registry import ProviderAppConfigRegistry
from perdura.infra.config.paths import PerduraPaths, default_base_config_path
from perdura.kernel.config import SecurityConfig
from perdura.kernel.execution.profile_config import OTelConfig
from pydantic import BaseModel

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


def read_final_bootstrap_config(
    path: Path,
    *,
    providers: ProviderAppConfigRegistry,
) -> FinalBootstrapConfig:
    """Validate one static config file with no repair, pruning, or writeback."""

    if not path.exists():
        raise ValueError(
            "bootstrap_reader.py:read_final_bootstrap_config: required runtime "
            "configuration file does not exist; "
            f"path={str(path)!r} required_field="
            "'runtime.execution.runtime_operation_timeout_seconds'"
        )
    unresolved = _unresolved_mapping(path)
    _validate_unresolved_shape(unresolved, providers=providers)
    raw_config = _resolve_mapping(unresolved, path=path)
    return _validate_final_mapping(raw_config, providers=providers)


def _unresolved_mapping(path: Path) -> dict[str, object]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    mapping = _string_mapping(loaded, path=path)
    _normalize_historical_keys(mapping, path=path)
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


def _normalize_historical_keys(mapping: dict[str, object], *, path: Path) -> None:
    """Translate or drop historical keys in each source before overlay merge."""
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
    security = config.get("security")
    if isinstance(security, Mapping):
        # The queue length of the transport every sandbox once shared.
        config["security"] = {
            name: item for name, item in security.items() if name != "sandbox_zmq_hwm"
        }
    mapping["runtime"] = config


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


def _validate_unresolved_shape(
    raw_config: Mapping[str, object],
    *,
    providers: ProviderAppConfigRegistry,
) -> None:
    validate_mapping_against_model(raw_config, model=FinalBootstrapConfig)
    raw_provider_config = raw_config.get("provider_app_config", {})
    if not isinstance(raw_provider_config, Mapping):
        return
    definitions = {
        definition.provider_id: definition for definition in providers.definitions
    }
    for raw_provider_id, raw_payload in raw_provider_config.items():
        if not isinstance(raw_provider_id, str):
            raise ValueError(
                "read_final_bootstrap_config: provider id must be a string; "
                f"provider_id={raw_provider_id!r}"
            )
        definition = definitions.get(raw_provider_id)
        if definition is None:
            raise ValueError(
                "read_final_bootstrap_config: unknown provider; "
                f"provider_id={raw_provider_id!r} "
                f"available={tuple(sorted(definitions))!r}"
            )
        validate_mapping_against_model(
            raw_payload,
            model=definition.payload_model,
            prefix=("provider_app_config", raw_provider_id),
        )


def _validate_final_mapping(
    raw_config: Mapping[str, object],
    *,
    providers: ProviderAppConfigRegistry,
) -> FinalBootstrapConfig:
    raw_provider_config = raw_config.get("provider_app_config", {})
    validated_provider_config = providers.validate(raw_provider_config)
    config_without_provider = {
        key: item for key, item in raw_config.items() if key != "provider_app_config"
    }
    final_input = {
        **config_without_provider,
        "provider_app_config": validated_provider_config,
    }
    return FinalBootstrapConfig.model_validate(final_input)


def read_merged_final_bootstrap_config(
    base_path: Path,
    overlay_path: Path,
    *,
    providers: ProviderAppConfigRegistry,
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
    _validate_unresolved_shape(unresolved_mapping, providers=providers)
    merged_mapping = _resolve_mapping(unresolved_mapping, path=overlay_path)
    return _validate_final_mapping(merged_mapping, providers=providers)


def resolve_final_bootstrap_config(
    config: BaseModel | None,
    *,
    paths: PerduraPaths,
    providers: ProviderAppConfigRegistry,
) -> FinalBootstrapConfig:
    """Resolve the supported composition inputs into one immutable config."""

    if config is None:
        return read_merged_final_bootstrap_config(
            default_base_config_path(),
            paths.config_path,
            providers=providers,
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
