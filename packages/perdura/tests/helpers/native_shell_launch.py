"""Compile standalone native Shell fixtures and hold their actual launch sources.

The production session constructor still owns process creation and attestation.
This fixture supplies the compiler's metadata, an actual retained cwd, and
captured dotenv bytes from the allocated constructor roots.
"""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.context import ExecutionSettings, FilesystemDirectoryPort
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    runtime_environment_root,
    writable_artifact_roots,
)
from perdura.infra.runtime.execution.process_environment_preparation import (
    capture_startup_task_dotenv,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import ContextId, OperationId, RunId


@dataclass(frozen=True)
class NativeShellLaunch:
    plan: CompiledRunSandboxProfile
    directory: FilesystemDirectoryPort
    task_dotenv: CapturedTaskDotenv


@contextmanager
def native_shell_launch(
    *,
    workdir: Path,
    context_id: ContextId,
    run_id: RunId,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    runtime_ro_paths: tuple[Path, ...],
    runtime_root: Path | None = None,
    environment_root: Path | None = None,
    media_inputs_root: Path | None = None,
    private_root: Path | None = None,
    instance_root: Path | None = None,
    constructor_private_tmp: bool = False,
    workspace_namespace: FilesystemNamespace = FilesystemNamespace.HOST,
) -> Iterator[NativeShellLaunch]:
    runtime = workdir / "runtime" if runtime_root is None else runtime_root
    environment = (
        workdir / "environment" if environment_root is None else environment_root
    )
    media = workdir / "media-inputs" if media_inputs_root is None else media_inputs_root
    private = workdir / ".perdura" if private_root is None else private_root
    owner_root = (
        workdir.parent / f"{workdir.name}-owner"
        if instance_root is None
        else instance_root
    )
    for root in (workdir, runtime, environment, media, private, owner_root):
        root.mkdir(parents=True, exist_ok=True)
    # As the production launch and Task environment do, create the roots the
    # profile binds writable before any process is constructed over them.
    for root in (
        *writable_artifact_roots(
            runtime / "artifacts", media, is_symlink=Path.is_symlink
        ),
        runtime_environment_root(environment),
        runtime / "package-cache",
    ):
        root.mkdir(parents=True, exist_ok=True)
    record = ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        goal="Native Shell fixture",
    )
    lineage = ContextLineage(nodes=(record,))
    settings = ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE)
    policy = CurrentFilePolicy(
        instance_id=LOCAL_INSTANCE_ID,
        context_id=context_id,
        goal_epoch=record.permission_goal_epoch,
        lineage=lineage,
    )
    projection = ContextFilesystemProjection(
        context_id=context_id,
        run_id=run_id,
        workdir=workdir,
        shared_root=private,
        user_root=workdir,
        workspace_namespace=workspace_namespace,
        workspace_owner_context_id=(
            context_id if workspace_namespace is FilesystemNamespace.TASK else None
        ),
        user_namespace=workspace_namespace,
        user_owner_context_id=(
            context_id if workspace_namespace is FilesystemNamespace.TASK else None
        ),
    )
    run = RunRecord(
        permission_goal_epoch=record.permission_goal_epoch,
        invocation=RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("native-shell-fixture"),
        ),
        responsible_endpoint_id=context_endpoint_id(context_id),
        driver=LlmDriverSpec(
            kind=DriverKind.LLM, model_id=None, description="Native Shell fixture"
        ),
        configuration=resolve_context(lineage, defaults=settings),
        system_recovery_ceiling=3,
    )
    plan = ContextRunSandboxProfileResolver(
        instance_root=owner_root,
        task_environment_cache_root=owner_root / "task-cache",
        host_environment=host_environment,
        host_execution=host_execution,
        protected_storage_roots=lambda: (),
        protected_storage_directories=lambda: (),
        sealed_runtime_roots=lambda _: runtime_ro_paths,
        plugin_packages=lambda _: (),
    )(
        activation=RunActivation(
            run=run,
            goal_signature=record.goal_signature,
            attempt=AttemptOrdinal(1),
            settings=settings,
            file_policy=policy,
        ),
        projection=projection,
        runtime_root=runtime,
        environment_root=environment,
        media_inputs_root=media,
        constructor_private_tmp=constructor_private_tmp,
    )
    with ExitStack() as release:
        sources = NativeFilesystemLaunchLease.acquire(
            sources=plan.sources,
            bindings=(),
            profile=plan.profile,
            process_home_lease=None,
            constructor_private_tmp=constructor_private_tmp,
        )
        release.callback(sources.close)
        resources = HostFilesystemResources(
            None,
            instance_id=LOCAL_INSTANCE_ID,
            origin_intents=sources.intents,
            storage_profile=plan.profile,
        )
        release.callback(resources.close)
        target = resources.prepare_host_target(
            str(workdir), FilesystemObjectExtent.DIRECTORY
        )
        release.callback(target.close)
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                **target.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            ),
            level=PermissionLevel.READ,
        )
        observation = target.observe_route()
        decision = policy.resolve(
            (requirement,),
            ownership=plan.ownership,
            refusal_aliases=(
                (
                    requirement,
                    tuple(
                        FilesystemPermissionObject(
                            **identity.model_dump(),
                            extent=FilesystemObjectExtent.DIRECTORY,
                        )
                        for identity in dict.fromkeys(
                            (
                                observation.requested_identity,
                                *observation.alias_identities,
                            )
                        )
                    ),
                ),
            ),
        )
        if not decision.permits_effect:
            raise PermissionError(
                "The native Shell fixture cannot authorize its actual cwd"
            )
        directory = target.retain_directory(observation)
        release.callback(directory.close)
        dotenv = capture_startup_task_dotenv(
            policy=policy, filesystem=projection, storage_profile=plan.profile
        )
        yield NativeShellLaunch(plan, directory, dotenv)
