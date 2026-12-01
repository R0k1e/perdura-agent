"""Persistence ports consumed by application configuration services."""

from pathlib import Path
from typing import Protocol


class ApplicationPaths(Protocol):
    @property
    def repo_root(self) -> Path: ...

    @property
    def instance_dir(self) -> Path: ...

    @property
    def config_path(self) -> Path: ...


class ConfigStorage(Protocol):
    @property
    def paths(self) -> ApplicationPaths: ...

    def read_config(self) -> dict[str, object]: ...


__all__ = [
    "ApplicationPaths",
    "ConfigStorage",
]
