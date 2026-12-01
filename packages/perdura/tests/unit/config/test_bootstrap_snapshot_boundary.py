from __future__ import annotations

from pathlib import Path

import yaml
from helpers.config_service import (
    build_test_bootstrap_config,
    build_test_secret_backend,
)
from helpers.instance_state import build_empty_instance_state
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
)
from perdura.app.config.service import ConfigService
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.config.store import ConfigStore
from perdura.primitive.secrets import SecretBackendKind


def _service(
    tmp_path: Path,
    *,
    bootstrap_config: FinalBootstrapConfig,
) -> tuple[ConfigService, ConfigStore]:
    storage = ConfigStore(
        build_instance_paths(
            repo_root=tmp_path,
            instance_dir=tmp_path / "instance",
        )
    )
    return (
        ConfigService(
            bootstrap_config=bootstrap_config,
            storage=storage,
            secret_backend=build_test_secret_backend(storage.paths.instance_dir),
            instance_state=build_empty_instance_state,
            plugin_registry=None,
        ),
        storage,
    )


def test_config_service_uses_validated_bootstrap_snapshot(
    tmp_path: Path,
) -> None:
    bootstrap = build_test_bootstrap_config()
    service, storage = _service(tmp_path, bootstrap_config=bootstrap)
    keyring_backend = "keyring"  # pragma: allowlist secret
    storage.paths.config_path.write_text(
        yaml.safe_dump(
            {
                "runtime": {"security": {"secret_backend": keyring_backend}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    assert service.secret_backend_kind() is SecretBackendKind.LOCAL
