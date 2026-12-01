"""Prepared optional dotenv sources and their captured immutable contents."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    PermissionRequirement,
)
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from perdura.abi.execution.context import ExecutionFileAdmission


class CapturedTaskDotenv(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    job_text: str | None
    task_text: str | None


class PreparedTaskEnvironmentPort(Protocol):
    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def refusal_aliases(self) -> FilesystemRefusalAliases: ...

    async def capture(
        self,
        ctx: ExecutionFileAdmission,
        *,
        requirements: tuple[PermissionRequirement, ...] = (),
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> CapturedTaskDotenv: ...

    def require_current(self) -> None: ...

    def close(self) -> None: ...
