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
            "'runtime.step_execution.runtime_operation_timeout_seconds'"
        )
    unresolved = _unresolved_mapping(path)
    _validate_unresolved_shape(unresolved, providers=providers)
    raw_config = _resolve_mapping(unresolved, path=path)
    return _validate_final_mapping(raw_config, providers=providers)


def _unresolved_mapping(path: Path) -> dict[str, object]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return _string_mapping(loaded, path=path)


def _resolve_mapping(value: Mapping[str, object], *, path: Path) -> dict[str, object]:
    resolved = OmegaConf.to_container(OmegaConf.create(dict(value)), resolve=True)
    return _string_mapping(resolved, path=path)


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
