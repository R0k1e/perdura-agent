"""Production sandbox launch from one admitted Context and Run."""

from pathlib import Path
from typing import Protocol

from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
)
from perdura.kernel.context.resolution import BuiltContext
from perdura.kernel.execution.directives import RunActivation


class RunSandboxProfileResolver(Protocol):
    def __call__(
        self,
        *,
        activation: RunActivation,
        configuration: BuiltContext,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        constructor_private_tmp: bool,
        runtime_ipc_root: Path | None = None,
        isolation_released: bool = False,
        constructs_process_home: bool = True,
    ) -> CompiledRunSandboxProfile: ...

    def compile_for_owner(
        self,
        *,
        policy: CurrentFilePolicy,
        configuration: BuiltContext,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        constructor_private_tmp: bool,
        runtime_ipc_root: Path | None,
        isolation_released: bool,
        publication_only: bool,
        constructs_process_home: bool,
    ) -> CompiledRunSandboxProfile:
        """The profile of a Context's own files, for code that names no Run."""
        ...
