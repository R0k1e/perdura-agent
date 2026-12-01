from perdura.app.config.ports import ConfigStorage
from pydantic import BaseModel, ConfigDict


class PathsSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    repo_root: str
    instance_dir: str
    config_path: str


def read_paths_settings(storage: ConfigStorage) -> PathsSettingsView:
    paths = storage.paths
    return PathsSettingsView(
        repo_root=str(paths.repo_root),
        instance_dir=str(paths.instance_dir),
        config_path=str(paths.config_path),
    )


__all__ = ["PathsSettingsView", "read_paths_settings"]
