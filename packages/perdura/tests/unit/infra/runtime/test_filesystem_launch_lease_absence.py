"""Absent positive descendants need no inode beyond an acquired same-mode parent."""

import os
import sys
from pathlib import Path

import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import (
    SandboxFileBoundary,
    SandboxFileRange,
    SandboxProfile,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import PermissionLevel
from perdura.infra.runtime.sandbox.filesystem_bind_plan import PlannedFilesystemBinding
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.primitive.identities import InstanceId


@pytest.mark.parametrize("level", (PermissionLevel.READ, PermissionLevel.READ_WRITE))
def test_absent_same_mode_child_keeps_the_actual_parent_source(
    tmp_path: Path, level: PermissionLevel
) -> None:
    visible = tmp_path / "visible"
    visible.write_bytes(b"held-directory-bytes")
    missing = tmp_path / ".env"
    instance = InstanceId("launch-absence")
    sources = FilesystemSourceRegistry(
        instance_id=instance,
        bindings=(
            source_binding(
                instance, tmp_path, FilesystemNamespace.HOST, None, resolve=Path.resolve
            ),
        ),
    )
    directory = SandboxFileRange(
        path=str(tmp_path), extent=FilesystemObjectExtent.DIRECTORY
    )
    child = SandboxFileRange(path=str(missing), extent=FilesystemObjectExtent.EXACT)
    lease = NativeFilesystemLaunchLease.acquire(
        sources=sources,
        bindings=(
            PlannedFilesystemBinding(child, sources.object_at(missing).identity, level),
            PlannedFilesystemBinding(
                directory, sources.object_at(tmp_path).identity, level
            ),
        ),
        profile=SandboxProfile(profile_id="actual-host-directory"),
        process_home_lease=None,
        constructor_private_tmp=False,
    )
    try:
        parent = next(
            binding
            for binding in lease.file_bindings
            if binding.destination == directory
        )
        descriptor = os.open("visible", os.O_RDONLY, dir_fd=parent.source_fd)
        try:
            assert os.read(descriptor, 1024) == b"held-directory-bytes"
        finally:
            os.close(descriptor)
        assert not missing.exists()
    finally:
        lease.close()


@pytest.mark.parametrize("restriction", ("mode", "none-hole", "exact-parent"))
def test_absent_child_with_another_mode_is_not_borrowed_from_its_parent(
    tmp_path: Path,
    restriction: str,
) -> None:
    instance = InstanceId("launch-absence")
    sources = FilesystemSourceRegistry(
        instance_id=instance,
        bindings=(
            source_binding(
                instance, tmp_path, FilesystemNamespace.HOST, None, resolve=Path.resolve
            ),
        ),
    )
    missing = tmp_path / ".env"
    with pytest.raises(FileNotFoundError):
        NativeFilesystemLaunchLease.acquire(
            sources=sources,
            bindings=(
                PlannedFilesystemBinding(
                    SandboxFileRange(
                        path=str(tmp_path),
                        extent=FilesystemObjectExtent.EXACT
                        if restriction == "exact-parent"
                        else FilesystemObjectExtent.DIRECTORY,
                    ),
                    sources.object_at(tmp_path).identity,
                    PermissionLevel.READ_WRITE,
                ),
                PlannedFilesystemBinding(
                    SandboxFileRange(
                        path=str(missing), extent=FilesystemObjectExtent.EXACT
                    ),
                    sources.object_at(missing).identity,
                    PermissionLevel.READ
                    if restriction == "mode"
                    else PermissionLevel.READ_WRITE,
                ),
            ),
            profile=SandboxProfile(
                profile_id="actual-host-directory",
                file_refusals=(
                    SandboxFileBoundary(
                        path=str(missing), extent=FilesystemObjectExtent.EXACT
                    ),
                )
                if restriction == "none-hole"
                else (),
            ),
            process_home_lease=None,
            constructor_private_tmp=False,
        )
    assert not missing.exists()


@pytest.mark.parametrize("route", ("nested-source", "symlink"))
def test_a_child_with_its_own_source_or_alias_keeps_its_pinned_bytes(
    tmp_path: Path, route: str
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    nested = root / "nested"
    nested.mkdir()
    actual = nested / "value"
    actual.write_bytes(b"original-held-bytes")
    child = actual
    instance = InstanceId("launch-source-witness")
    placements = [
        source_binding(
            instance, root, FilesystemNamespace.HOST, None, resolve=Path.resolve
        )
    ]
    if route == "nested-source":
        placements.append(
            source_binding(
                instance, nested, FilesystemNamespace.HOST, None, resolve=Path.resolve
            )
        )
    else:
        child = root / "alias"
        child.symlink_to(Path("nested") / "value")
    sources = FilesystemSourceRegistry(instance_id=instance, bindings=tuple(placements))
    lease = NativeFilesystemLaunchLease.acquire(
        sources=sources,
        bindings=(
            PlannedFilesystemBinding(
                SandboxFileRange(
                    path=str(root), extent=FilesystemObjectExtent.DIRECTORY
                ),
                sources.object_at(root).identity,
                PermissionLevel.READ,
            ),
            PlannedFilesystemBinding(
                SandboxFileRange(path=str(child), extent=FilesystemObjectExtent.EXACT),
                sources.object_at(child).identity,
                PermissionLevel.READ,
            ),
        ),
        profile=SandboxProfile(profile_id="separate-source-witness"),
        process_home_lease=None,
        constructor_private_tmp=False,
    )
    try:
        retained = next(
            binding
            for binding in lease.file_bindings
            if binding.destination.path == str(child)
        )
        actual.rename(nested / "old-value")
        actual.write_bytes(b"replacement-bytes")
        readable = (
            os.open(f"/proc/self/fd/{retained.source_fd}", os.O_RDONLY | os.O_CLOEXEC)
            if sys.platform == "linux"
            else os.dup(retained.source_fd)
        )
        try:
            assert os.path.samestat(os.fstat(readable), os.fstat(retained.source_fd))
            assert os.read(readable, 1024) == b"original-held-bytes"
        finally:
            os.close(readable)
    finally:
        lease.close()
