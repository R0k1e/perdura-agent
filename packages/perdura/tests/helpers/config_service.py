from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from perdura.abi.plugin.provider import ProviderCatalog
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
    FinalRuntimeBootstrapConfig,
)
from perdura.app.config.service import ConfigService
from perdura.app.secret_operations import SecretOperationPort
from perdura.infra.config.paths import build_instance_paths, resolve_perdura_paths
from perdura.infra.config.store import ConfigStore
from perdura.infra.persistence.security.secrets.factory import build_secret_backend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.config import RuntimeConfig, StepExecutionConfig

from helpers.instance_state import build_empty_instance_state

TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS = 30.0


def build_test_bootstrap_config() -> FinalBootstrapConfig:
    return FinalBootstrapConfig(
        runtime=FinalRuntimeBootstrapConfig(
            step_execution=StepExecutionConfig(
                runtime_operation_timeout_seconds=(
                    TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS
                )
            )
        ),
    )


def build_test_runtime_config() -> RuntimeConfig:
    return RuntimeConfig(
        step_execution=StepExecutionConfig(
            runtime_operation_timeout_seconds=TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS
        )
    )


def build_test_secret_backend(instance_dir: Path) -> SecretOperationBackend:
    secrets_dir = instance_dir / "secrets"
    return SecretOperationBackend(
        secrets_dir / "operations.json",
        build_secret_backend(
            build_test_bootstrap_config().runtime.security.secret_backend,
            secrets_dir,
        ),
    )


def build_test_config_service(
    root: Path | None = None,
    *,
    instance_dir: Path | None = None,
    bootstrap_config: FinalBootstrapConfig | None = None,
    plugin_registry: ProviderCatalog | None = None,
    storage: ConfigStore | None = None,
    secret_backend: SecretOperationPort | None = None,
    instance_state: Callable[[], InstanceState] | None = None,
) -> ConfigService:
    paths = (
        resolve_perdura_paths()
        if root is None
        else build_instance_paths(
            repo_root=root,
            instance_dir=instance_dir or root / ".perdura",
        )
    )
    resolved_storage = storage or ConfigStore(paths)
    return ConfigService(
        bootstrap_config=bootstrap_config or build_test_bootstrap_config(),
        storage=resolved_storage,
        secret_backend=(
            secret_backend
            or build_test_secret_backend(resolved_storage.paths.instance_dir)
        ),
        instance_state=instance_state or build_empty_instance_state,
        plugin_registry=plugin_registry,
    )


__all__ = [
    "TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS",
    "build_test_bootstrap_config",
    "build_test_config_service",
    "build_test_runtime_config",
    "build_test_secret_backend",
]
