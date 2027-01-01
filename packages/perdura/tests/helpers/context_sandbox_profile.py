"""The sandbox profile that a Context's own code runs under."""

from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.context import ExecutionSettings
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
    ContextRunSandboxProfileResolver,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.primitive.identities import InstanceId


@dataclass(frozen=True)
class CodeAuthority:
    """The file permissions and settings a Context's code starts under."""

    policy: CurrentFilePolicy
    configuration: ResolvedContext


def code_authority(
    record: ContextRecord,
    instance_id: InstanceId,
    *,
    lineage: ContextLineage | None = None,
    defaults: ExecutionSettings | None = None,
) -> CodeAuthority:
    lineage = lineage or ContextLineage(nodes=(record,))
    return CodeAuthority(
        policy=CurrentFilePolicy(
            instance_id=instance_id,
            context_id=record.context_id,
            goal_epoch=record.permission_goal_epoch,
            lineage=lineage,
        ),
        configuration=resolve_context(
            lineage, defaults=defaults or ExecutionSettings()
        ),
    )


def compiled_for_code(
    resolver: ContextRunSandboxProfileResolver,
    authority: CodeAuthority,
    *,
    projection: ContextFilesystemProjection,
    runtime_root: Path,
    environment_root: Path,
    media_inputs_root: Path,
    constructor_private_tmp: bool = False,
    isolation_released: bool = False,
) -> CompiledRunSandboxProfile:
    """Compile as the start of a Context's code does."""

    return resolver.compile_for_owner(
        policy=authority.policy,
        configuration=authority.configuration,
        projection=projection,
        runtime_root=runtime_root,
        environment_root=environment_root,
        media_inputs_root=media_inputs_root,
        constructor_private_tmp=constructor_private_tmp,
        runtime_ipc_root=None,
        isolation_released=isolation_released,
        publication_only=False,
        constructs_process_home=True,
    )
