"""Watching a directory that does not exist refuses with its path."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.file_watch_authority import file_watch_authority
from helpers.watched_context import open_watched_context
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.events import FileWatchDirectoryMissing
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.events.events import FileWatchSourceTool
from perdura.primitive.identities import ContextId

_OWNER = ContextId("watch-missing-dir")


class _HostTargetContext:
    def __init__(self, resources: HostFilesystemResources, workdir: Path) -> None:
        self._resources = resources
        self.workdir = workdir
        self.shared_dir = workdir

    async def prepare_host_resource_target(
        self,
        path: str,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ):
        return self._resources.prepare_host_target(
            path,
            extent=extent,
            follow_final_symlink=follow_final_symlink,
            is_write=required_access is FileAccess.READ_WRITE,
        )


@pytest.mark.anyio
async def test_a_missing_directory_cannot_supply_prepared_source_evidence(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = await open_watched_context(instance, _OWNER, workspace=workspace)
    authority = file_watch_authority(runtime, instance)
    resources = HostFilesystemResources(None, instance_id=LOCAL_INSTANCE_ID)
    try:
        ctx = _HostTargetContext(resources, workspace)
        with pytest.raises(FileWatchDirectoryMissing) as refused:
            await authority.prepare(
                FileWatchSourceTool()([f"{tmp_path}/not-yet/*"]),
                ctx,  # type: ignore[arg-type]
            )
    finally:
        resources.close()
        authority.close_context(_OWNER)
        await runtime.close()

    assert refused.value.directory == str(tmp_path / "not-yet")
