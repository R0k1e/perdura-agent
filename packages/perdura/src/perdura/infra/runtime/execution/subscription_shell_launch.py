"""Hold a Context-owned invocation's native launch sources without constructing a Run or Step."""

from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from anyio.to_thread import run_sync
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.network import (
    NetworkEgressPort,
    TaskSessionControlledEgressRoute,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import AppPortOperationOrigin
from perdura.abi.execution.workdir import runtime_environment_root
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.abi.plugin.shell_runtime import ContextShellLaunchOwner
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_cache_key,
    context_runtime_root,
)
from perdura.infra.runtime.execution.host_execution_file_admission import (
    CurrentFilePolicyResolver,
    HostExecutionFileAdmission,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.resolution import BuiltContext
from perdura.primitive.identities import ContextId, InstanceId


@dataclass(frozen=True)
class SubscriptionShellLaunch(HostExecutionFileAdmission):
    """A Context-owned invocation's held source observations and shared execution admission."""

    owner: ContextShellLaunchOwner
    context_id: ContextId
    workdir: Path
    shared_dir: Path
    process_boundary: ResolvedProcessBoundary
    network_egress: NetworkEgressPort | None
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...]
    file_policy_resolver: CurrentFilePolicyResolver
    execution_profile_resolver: Callable[[CurrentFilePolicy], ExecutionFilesystemPlan]
    publication_profile_resolver: Callable[[CurrentFilePolicy], SandboxProfile]
    _instance: InstanceId
    _ownership: tuple[PermissionRequirement, ...]
    _resources: HostFilesystemResources

    @property
    def instance_id(self) -> InstanceId:
        return self._instance

    @property
    def filesystem_ownership(self) -> tuple[PermissionRequirement, ...]:
        return self._ownership

    def file_service_resources(self) -> HostFilesystemResources:
        return self._resources

    def permission_revision(self) -> ContextShellLaunchOwner:
        return self.owner

    async def require_execution_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        missing: tuple[PermissionRequirement, ...],
        ownership: tuple[PermissionRequirement, ...],
        refusal_aliases: FilesystemRefusalAliases,
    ) -> None:
        raise PermissionUnavailableError(missing)


class AppConfinementUnavailable(RuntimeError):
    pass


def _with_the_provisioned_environment(
    plan: CompiledRunSandboxProfile, environment_root: Path
) -> CompiledRunSandboxProfile:
    """The plan, granting the Python environment only where it exists.

    A CodeRun's start provisions the environment; a command does not, and an
    empty directory in its place would discard what an evicted environment
    recorded. A grant without a directory fails the start of the command.
    """
    environment = runtime_environment_root(environment_root)
    if environment.is_dir():
        return plan
    absent = str(environment.resolve())
    return replace(
        plan,
        profile=plan.profile.model_copy(
            update={
                "runtime_rw_paths": tuple(
                    path for path in plan.profile.runtime_rw_paths if path != absent
                )
            }
        ),
    )


@dataclass(frozen=True)
class SubscriptionShellLaunchFactory:
    instance_root: Path
    profiles: ContextRunSandboxProfileResolver
    process_boundary: ResolvedProcessBoundary
    context_runtime_cache: CacheArea

    @asynccontextmanager
    async def acquire(
        self,
        *,
        owner: ContextShellLaunchOwner,
        configuration: BuiltContext,
        projection: ContextFilesystemProjection,
        file_policy_resolver: CurrentFilePolicyResolver,
        network_egress: NetworkEgressPort | None,
        task_session_controlled_routes: tuple[
            TaskSessionControlledEgressRoute, ...
        ] = (),
    ) -> AsyncIterator[SubscriptionShellLaunch]:
        if projection.run_id is not None:
            raise ValueError(
                "Context shell launch requires a Context filesystem projection"
            )
        context_id = projection.context_id
        runtime_root = context_runtime_root(self.instance_root, context_id)
        environment_root = context_environment_root(self.instance_root, context_id)
        media_inputs_root = context_media_inputs_root(self.instance_root, context_id)
        roots = partial(
            self.profiles.compile_for_owner,
            configuration=configuration,
            projection=projection,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            runtime_ipc_root=None,
            constructs_process_home=True,
        )
        with ExitStack() as stack:
            stack.enter_context(
                self.context_runtime_cache.hold(
                    context_runtime_cache_key(context_id),
                    build=Path.mkdir,
                    verify=Path.is_dir,
                )
            )
            async with file_policy_resolver() as policy:
                boundary = resolve_boundary_for_mode(
                    self.process_boundary, policy.lineage.sandbox
                )
                if isinstance(owner, AppPortOperationOrigin) and (
                    boundary.isolation_released
                    or ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION
                    not in boundary.guarantees
                    or ProcessBoundaryGuarantee.NETWORK_ISOLATION
                    not in boundary.guarantees
                ):
                    raise AppConfinementUnavailable(
                        "The Host cannot confine this App command."
                    )
                private_tmp = (
                    boundary.kind is ProcessBoundaryKind.BWRAP
                    and not boundary.isolation_released
                )

                def execution(
                    *, policy: CurrentFilePolicy
                ) -> CompiledRunSandboxProfile:
                    return _with_the_provisioned_environment(
                        roots(
                            policy=policy,
                            constructor_private_tmp=private_tmp,
                            isolation_released=boundary.isolation_released,
                            publication_only=False,
                        ),
                        environment_root,
                    )

                # A Context can serve App commands before it has ever opened a Run.
                for directory in (
                    environment_root,
                    media_inputs_root,
                    runtime_root / "package-cache",
                ):
                    directory.mkdir(exist_ok=True)
                plan = await run_sync(partial(execution, policy=policy))

                def acquire_sources(stack: ExitStack) -> HostFilesystemResources:
                    source_lease = NativeFilesystemLaunchLease.acquire(
                        sources=plan.sources,
                        bindings=(),
                        profile=plan.profile,
                        process_home_lease=None,
                        constructor_private_tmp=private_tmp,
                    )
                    stack.callback(source_lease.close)
                    resources = HostFilesystemResources(
                        None,
                        instance_id=policy.instance_id,
                        origin_intents=source_lease.intents,
                        storage_profile=plan.profile,
                    )
                    stack.callback(resources.close)
                    return resources

                instance_id = policy.instance_id

            def current_execution(policy: CurrentFilePolicy) -> ExecutionFilesystemPlan:
                if (
                    resolve_boundary_for_mode(
                        self.process_boundary, policy.lineage.sandbox
                    )
                    != boundary
                ):
                    raise PermissionError(
                        "Shell process boundary changed during preparation"
                    )
                return execution(policy=policy)

            def publication(policy: CurrentFilePolicy) -> SandboxProfile:
                return roots(
                    policy=policy,
                    constructor_private_tmp=False,
                    isolation_released=False,
                    publication_only=True,
                ).profile

            resources = await run_sync(acquire_sources, stack)
            yield SubscriptionShellLaunch(
                owner=owner,
                context_id=context_id,
                workdir=projection.workdir,
                shared_dir=projection.shared_root,
                process_boundary=boundary,
                network_egress=network_egress,
                task_session_controlled_routes=task_session_controlled_routes,
                file_policy_resolver=file_policy_resolver,
                execution_profile_resolver=current_execution,
                publication_profile_resolver=publication,
                _instance=instance_id,
                _ownership=plan.ownership,
                _resources=resources,
            )
