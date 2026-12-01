from __future__ import annotations

import yaml
from perdura.infra.config.paths import (
    PerduraPaths,
    ensure_instance_dir,
    resolve_perdura_paths,
)


class ConfigStore:
    """Read-only file IO boundary for the optional configuration overlay.

    The product never writes this file: runtime settings are Messages and the
    overlay is an operator-owned escape hatch. There is deliberately no writer.
    """

    def __init__(self, paths: PerduraPaths | None = None) -> None:
        self.paths = ensure_instance_dir(paths or resolve_perdura_paths())

    def read_config(self) -> dict[str, object]:
        if not self.paths.config_path.exists():
            return {}
        data = yaml.safe_load(self.paths.config_path.read_text(encoding="utf-8"))
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(
                "ConfigStore.read_config: invalid config at "
                f"{self.paths.config_path}: expected mapping, got {type(data).__name__}"
            )
        return {str(key): value for key, value in data.items()}
