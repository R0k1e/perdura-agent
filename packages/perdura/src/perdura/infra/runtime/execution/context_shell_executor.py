"""Run one Context-owned shell command through the registered persistent shell."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from pathlib import Path

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.handle_work import EffectEntry
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
from perdura.abi.execution.syscall import (
    OperationPhase,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.json import JsonObject
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    declared_secret_leaves,
    fill_secret_leaves,
    leaves_secret_names,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import SecretNotBoundError
from perdura.abi.plugin.shell_runtime import (
    ContextShellLaunchOwner,
    SubscriptionShellExecutionPort,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    ShellInvocationIdentity,
)
from perdura.abi.tool.shell_arguments import (
    SHELL_SPAWN_SECRET_INPUTS,
    ShellSpawnArguments,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.secret_materialization import (
    current_secret_binding,
    materialize_current_secrets,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.secret_reads import read_secrets
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_live_permissions import (
    ContextOwnedPermissions,
    HeldPermissionLineage,
)
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.execution.context_network_admission import (
    ContextNetworkAdmission,
)
from perdura.infra.runtime.execution.subscription_shell_launch import (
    SubscriptionShellLaunchFactory,
)
from perdura.infra.runtime.open_connections import OpenConnections
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
)
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.syscall.commands import OperationEnd
from perdura.primitive.identities import (
    ContextId,
    OperationId,
)

_BACKGROUND_SHELL_WIDTH = 4


class ContextShellExecutor:
    def __init__(
        self,
        *,
        runtime: ContextHostRuntime,
        coordinator: ContextAdmissionCoordinator,
        configurations: ContextRuntimeQueries,
        filesystems: CurrentRunFilesystem,
        launch: SubscriptionShellLaunchFactory,
        secret_backend: SecretOperationPort,
        approval_grants: HostApprovalGrants,
        connections: OpenConnections,
        host_environment: HostExecutionSnapshot,
        host_execution: HostExecutionPolicy,
        upstream_proxy: TaskEgressUpstreamProxy | None,
    ) -> None:
        self._runtime = runtime
        self._coordinator = coordinator
        self._configurations = configurations
        self._filesystems = filesystems
        self._launch = launch
        self._secret_backend = secret_backend
        self._approval_grants = approval_grants
        self._connections = connections
        self._host_environment = host_environment
        self._host_execution = host_execution
        self._upstream_proxy = upstream_proxy

    async def launch_one(
        self,
        context_id: ContextId,
        origin: ContextShellLaunchOwner,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        call: ShellSpawnArguments,
        require_unstarted: Callable[[], None],
        entry: EffectEntry,
        *,
        stdout_limit: int | None = None,
    ) -> OperationEnd:
        async with self._coordinator.hold():
            state = await self._runtime.now(context_id)
            require_unstarted()
            configuration = await self._configurations.configuration_for_held(state)
            projection = self._filesystems.context_projection_held(configuration)
            driver = self._resolve_driver(configuration, context_id)

        @asynccontextmanager
        async def current_file_policy() -> AsyncIterator[CurrentFilePolicy]:
            async with self._configurations.current_lineage(context_id) as lineage:
                require_unstarted()
                current = self._configurations.resolve_lineage(lineage)
                if (
                    current.plugins != configuration.plugins
                    or self._filesystems.context_projection_held(current) != projection
                ):
                    raise OperationRefused(
                        "The shell's Context authority changed before launch."
                    )
                leaf = lineage.nodes[-1]
                with bind_approval_grants(
                    self._approval_grants,
                    str(context_id),
                    leaf.permission_goal_epoch,
                ):
                    yield CurrentFilePolicy(
                        instance_id=LOCAL_INSTANCE_ID,
                        context_id=context_id,
                        goal_epoch=leaf.permission_goal_epoch,
                        lineage=lineage,
                        agent_root=projection.shared_root,
                        workspace_root=projection.workdir,
                        personal_root=projection.user_root,
                        home=Path.home(),
                    )

        def egress_open() -> bool:
            current = self._runtime.contexts.read_at_once(
                context_id, lambda rows: rows.get(OPERATION, str(operation_id))
            )
            return (
                current is not None
                and current.origin == origin
                and current.phase is OperationPhase.EXECUTING
            )

        async with current_file_policy() as policy:
            boundary = resolve_boundary_for_mode(
                self._launch.process_boundary, policy.lineage.sandbox
            )
        egress = TaskEgressAuthority(
            admission=ContextNetworkAdmission(
                context_id,
                self._approval_grants,
                self._runtime.contexts,
                ContextOwnedPermissions(
                    ContextLivePermissions(
                        context_id,
                        HeldPermissionLineage(
                            self._runtime.contexts,
                            self._configurations,
                            self._coordinator,
                        ),
                    ),
                    self._coordinator,
                ),
                egress_open,
            ),
            isolation_released=boundary.isolation_released,
            upstream_proxy=self._upstream_proxy,
            connections=partial(self._connections.admitted, context_id),
            task_environment=build_task_process_environment(
                host_environment=self._host_environment,
                host_execution=self._host_execution,
                task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                workdir=projection.workdir,
                runtime={},
                isolation_released=boundary.isolation_released,
            ),
        )

        async def admitted_open() -> ResolvedSecretArguments | None:
            async with current_file_policy() as policy:
                require_unstarted()
                configuration = self._configurations.resolve_lineage(policy.lineage)
                resolved = await self._resolve_secrets(call, configuration, policy)
                await entry.start(None)
                return resolved

        async def authorize_open() -> ResolvedSecretArguments | None:
            return await read_secrets(nullcontext, admitted_open)

        async with self._launch.acquire(
            owner=origin,
            configuration=configuration,
            projection=projection,
            file_policy_resolver=current_file_policy,
            network_egress=egress,
        ) as ctx:
            outcome = await driver.run_subscription_spawn(
                ctx=ctx,
                owner=origin,
                operation_id=operation_id,
                identity=identity,
                call=call,
                authorize_open=authorize_open,
                stdout_limit=stdout_limit,
            )
        completion = outcome.completion
        failed = isinstance(completion, HandleCompletionWithError)
        return OperationEnd(
            outcome=completion.status,
            result=None if failed else completion.result,
            error=completion.error if failed else None,
            shell_execution=outcome.execution,
        )

    def _resolve_driver(
        self, configuration: BuiltContext, context_id: ContextId
    ) -> SubscriptionShellExecutionPort:
        runtime = self._configurations.runtime_for(configuration)
        registry = runtime.registry
        chain = contribution_owner_chain(
            context_lineage=tuple(node.context_id for node in configuration.lineage)
        )
        for name in ("shell.new_session", "shell.spawn"):
            condition = registry.resolve_syscall_availability(name)
            if condition is None or not condition.allows(
                configuration.layer,
                caller=context_id,
                arguments={"context_id": str(context_id)},
            ):
                raise OperationRefused(
                    "This Context cannot call the Context shell tool."
                )
        new_session = runtime.driver_registry.resolve_runtime_execution_registrar(
            "shell.new_session", chain=chain
        )
        spawn = runtime.driver_registry.resolve_runtime_execution_registrar(
            "shell.spawn", chain=chain
        )
        if new_session is None or new_session is not spawn:
            raise OperationRefused(
                "The Context shell tools have no common registered provider."
            )
        if not isinstance(spawn, SubscriptionShellExecutionPort):
            raise OperationRefused(
                "The selected shell provider cannot acquire a fresh receiver."
            )
        return spawn

    async def _resolve_secrets(
        self,
        spawn: ShellSpawnArguments,
        configuration: ResolvedContext,
        policy: CurrentFilePolicy,
    ) -> ResolvedSecretArguments | None:
        call = spawn.model_dump(mode="json")
        arguments: JsonObject = {**call, "env": dict(call["env"])}
        leaves = declared_secret_leaves(arguments, SHELL_SPAWN_SECRET_INPUTS)
        if not leaves:
            return None
        bindings = []
        for name in leaves_secret_names(leaves):
            binding = current_secret_binding(
                name, configuration=configuration, instance=self._runtime.state
            )
            if binding is None:
                raise SecretNotBoundError(
                    f"Secret reference has no committed binding; name={name!r}"
                )
            bindings.append(binding)

        async def authorize(
            requirements: tuple[PermissionRequirement, ...],
            ownership: tuple[PermissionRequirement, ...],
            disclosure: PermissionDisclosureContext,
        ) -> None:
            decision = policy.resolve(requirements, ownership=ownership)
            if decision.denied:
                raise PermissionDeniedError(
                    decision.denied, disclosure=disclosure, refusal=decision.refusal
                )
            if decision.missing:
                raise PermissionUnavailableError(
                    decision.missing, disclosure=disclosure
                )

        selected = tuple(bindings)
        resolver = await materialize_current_secrets(
            SecretMaterializationRequest(bindings=selected),
            context_id=policy.context_id,
            current_configuration=lambda: configuration,
            binding_configuration=lambda current: current,
            instance_state=lambda: self._runtime.state,
            inheritance_units=(),
            authorize=authorize,
            backend=self._secret_backend,
        )
        return fill_secret_leaves(arguments, leaves, resolver, selected)
