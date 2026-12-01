from __future__ import annotations

from pathlib import Path
from typing import Protocol

from perdura.abi.plugin.gateway import GatewaySpecSource


class PluginConfigService(Protocol):
    @property
    def instance_dir(self) -> Path: ...

    def read_plugin_config_payload(self, name: str) -> dict[str, object]: ...

    def read_secret_values(self) -> dict[str, str]: ...

    def resolve_secret_value(self, name: str) -> str | None: ...

    def require_plugin_registry(self) -> GatewaySpecSource: ...

    def secret_backend_kind(self) -> str: ...

    def secret_configured(self, name: str) -> bool: ...


__all__ = [
    "PluginConfigService",
]
