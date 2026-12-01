"""A workspace folder policy for services whose test creates no folder workspace."""

from pathlib import Path

from perdura.app.workspace_folder import WorkspaceFolderPolicy


def workspace_folder_policy(instance_root: Path) -> WorkspaceFolderPolicy:
    return WorkspaceFolderPolicy(
        instance_root=instance_root,
        protected_storage_roots=tuple,
        host_home=Path.home(),
    )
