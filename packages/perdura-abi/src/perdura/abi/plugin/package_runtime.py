"""Host execution boundary for packages in the current Run environment."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.context import FilesystemDirectoryPort, StepKernelCtx
from perdura.abi.execution.task_environment import PreparedTaskEnvironmentPort
from perdura.abi.plugin.host_ports import PermissionTargetEvidence
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    PermissionRequirement,
    PythonEnvironmentPermissionObject,
)
from perdura.abi.tool.results import ShellResult
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict, field_validator

PACKAGE_COMMAND_TIMEOUT_SECONDS = 120.0


class PackageAction(StrEnum):
    INSTALL = "install"
    REMOVE = "remove"
    LIST = "list"


class PackageListRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PackageMutationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    spec: str

    @field_validator("spec")
    @classmethod
    def validate_spec(cls, value: str) -> str:
        if not value.strip() or value.startswith("-"):
            raise ValueError("spec must be a non-empty distribution specification")
        return value


type PackageRequest = PackageListRequest | PackageMutationRequest


class PreparedPackageCommand(BaseModel):
    """The exact managed environment and argv selected before authorization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: PackageAction
    request: PackageRequest
    environment: PythonEnvironmentPermissionObject
    context_id: ContextId
    # The Run of a Step that asked; code names none.
    run_id: RunId | None
    interpreter: Path
    workdir: Path
    argv: tuple[str, ...]
    process_environment: tuple[tuple[str, str], ...] = ()


class PreparedPackageExecution(Protocol):
    """An immutable command and the live sources its eventual execution retains."""

    @property
    def command(self) -> PreparedPackageCommand: ...
    @property
    def launch_directory(self) -> FilesystemDirectoryPort: ...
    @property
    def task_environment(self) -> PreparedTaskEnvironmentPort: ...
    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]: ...
    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...
    @property
    def refusal_aliases(self) -> FilesystemRefusalAliases: ...
    @property
    def target_evidence(self) -> tuple[PermissionTargetEvidence, ...]: ...
    def transfer(self) -> None:
        """Transfer source leases from the submitting call to its accepted Handle."""
        ...

    def close(self) -> None:
        """Release a preparation that never transferred to an accepted Handle."""
        ...

    def release(self) -> None:
        """Release every source after the owning Handle settles, including cancellation."""
        ...

    async def run(
        self,
        ctx: StepKernelCtx,
        launch: Callable[[PreparedPackageCommand], Awaitable[ShellResult]],
    ) -> ShellResult: ...


class PackageMutationPreparationPort(Protocol):
    """Freeze managed environment and source metadata without an installer effect."""

    async def __call__(
        self, command: PreparedPackageCommand, ctx: StepKernelCtx
    ) -> PreparedPackageExecution: ...


class PackageCommandPort(Protocol):
    async def prepare(
        self,
        action: PackageAction,
        request: PackageRequest,
        ctx: StepKernelCtx,
    ) -> PreparedPackageExecution: ...

    async def __call__(
        self,
        prepared: PreparedPackageExecution,
        ctx: StepKernelCtx,
        *,
        operation_id: str,
    ) -> ShellResult: ...
