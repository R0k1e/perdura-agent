"""Host files given to a command stay held after the call that started it."""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.plugin.permission import FilesystemObjectExtent
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID

pytestmark = pytest.mark.contract_family("runtime.sandbox")


def test_the_sources_are_released_with_the_last_target(tmp_path: Path) -> None:
    released: list[bool] = []
    resources = HostFilesystemResources(
        None,
        instance_id=LOCAL_INSTANCE_ID,
        release_sources=lambda: released.append(True),
    )
    directory = resources.prepare_host_target(
        str(tmp_path), FilesystemObjectExtent.DIRECTORY
    )
    other = resources.prepare_host_target(
        str(tmp_path), FilesystemObjectExtent.DIRECTORY
    )
    resources.close()
    assert directory.observe_route().is_directory
    with pytest.raises(PermissionError, match="has ended"):
        resources.prepare_host_target(str(tmp_path), FilesystemObjectExtent.DIRECTORY)
    other.close()
    other.close()
    assert not released
    directory.close()
    resources.close()
    assert released == [True]
