"""Retention preserves an acquired filesystem source's identity."""

from pathlib import Path

import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import (
    SandboxFileGrant,
    SandboxFileRange,
    SandboxProfile,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import PermissionLevel
from perdura.infra.persistence.context.layout import context_media_inputs_root
from perdura.infra.runtime.retained_directory import reconcile_retained_children
from perdura.infra.runtime.sandbox.filesystem_bind_plan import PlannedFilesystemBinding
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.primitive.identities import ContextId, InstanceId

_CONTEXT_ID = ContextId("context-retained")


def _touch(root: Path, name: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text("data", encoding="utf-8")


@pytest.mark.parametrize("with_orphan", (False, True))
def test_media_retention_preserves_a_live_launch_source_and_still_refuses_replacement(
    tmp_path: Path,
    with_orphan: bool,
) -> None:
    inputs = context_media_inputs_root(tmp_path, _CONTEXT_ID)
    inputs.mkdir(parents=True)
    if with_orphan:
        _touch(inputs / "obsolete-media", "input")
    before = inputs.stat()
    binding = source_binding(
        InstanceId("media-retention"),
        inputs,
        FilesystemNamespace.TASK,
        _CONTEXT_ID,
        logical_root="/media-inputs",
        resolve=Path.resolve,
    )
    profile = SandboxProfile(
        profile_id="held-media-source",
        file_grants=(
            SandboxFileGrant(
                path=str(inputs),
                extent=FilesystemObjectExtent.DIRECTORY,
                level=PermissionLevel.READ,
            ),
        ),
    )
    lease = NativeFilesystemLaunchLease.acquire(
        sources=FilesystemSourceRegistry(
            instance_id=binding.identity.instance_id, bindings=(binding,)
        ),
        bindings=(
            PlannedFilesystemBinding(
                destination=SandboxFileRange(
                    path=str(inputs), extent=FilesystemObjectExtent.DIRECTORY
                ),
                identity=binding.identity,
                level=PermissionLevel.READ,
            ),
        ),
        profile=profile,
        process_home_lease=None,
        constructor_private_tmp=False,
    )
    try:
        # The shared retention primitive keeps a leased source root in place.
        reconcile_retained_children(inputs, frozenset(), keep_root_when_empty=True)
        assert inputs.is_dir()
        assert tuple(inputs.iterdir()) == ()
        inputs.mkdir(parents=True, exist_ok=True)
        after = inputs.stat()
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
        lease.require_current()

        # A genuinely different directory remains a refusal: keeping the root
        # during ordinary pruning grants no permission to replace its route.
        inputs.rename(inputs.with_name("replaced-media-source"))
        inputs.mkdir()
        with pytest.raises(PermissionError, match="Filesystem target route changed"):
            lease.require_current()
    finally:
        lease.close()
