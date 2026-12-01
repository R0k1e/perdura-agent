"""Transient native bind instructions backed by launch-owned descriptors."""

from dataclasses import dataclass

from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.sandbox import SandboxFileRange
from perdura.abi.plugin.permission import PermissionLevel


@dataclass(frozen=True)
class PlannedFilesystemBinding:
    destination: SandboxFileRange
    identity: FilesystemIdentity
    level: PermissionLevel

    def __post_init__(self) -> None:
        if self.level is PermissionLevel.NONE:
            raise ValueError("Filesystem binds require a resolved positive level")


@dataclass(frozen=True)
class NativeFilesystemBinding(PlannedFilesystemBinding):
    source_fd: int

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.source_fd < 0:
            raise ValueError("Native bindings require a held source descriptor")


@dataclass(frozen=True)
class NativeFilesystemDenialMask:
    """A launch-owned, inaccessible anonymous inode, never a Host source."""

    destination: SandboxFileRange
    source_fd: int

    def __post_init__(self) -> None:
        if self.source_fd < 0:
            raise ValueError("Native denial masks require a held descriptor")
