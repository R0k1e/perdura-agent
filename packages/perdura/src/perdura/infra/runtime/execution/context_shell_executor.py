"""Run one Context-owned shell command through the registered persistent shell."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallRequest,
    SyscallResult,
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
from perdura.abi.tool.results import ShellExecutionInterval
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
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
)
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    ResolvedContext,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.operation.handle_terminal_command import (
    terminal_syscall_command,
    terminal_syscall_command_name,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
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
        self._host_environment = host_environment
        self._host_execution = host_execution
        self._upstream_proxy = upstream_proxy

    async def record_request(
        self,
        context_id: ContextId,
        origin: ContextShellLaunchOwner,
        operation_id: OperationId,
        request: SyscallRequest,
        command_id: CommandId,
        *,
        app_lineage: ContextLineage | None = None,
    ) -> None:
        now = self._runtime.command_time()
        await self._runtime.commands.submit_held(
            context_id,
            Command(
                command_id=command_id,
                name=RECORD_SYSCALL_REQUEST,
                data=RecordSyscallRequest(
                    context_id=context_id,
                    run_id=None,
                    operation_id=operation_id,
                    origin=origin,
                    request=request,
                    app_lineage=app_lineage,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=now,
                    deadline_at=None,
                    host_handle_source_operation_id=None,
                ),
            ),
            deadline=self._runtime.new_deadline(),
        )

    async def launch_one(
        self,
        context_id: ContextId,
        origin: ContextShellLaunchOwner,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        call: ShellSpawnArguments,
        require_unstarted: Callable[[], OperationRecord],
        *,
        stdout_limit: int | None = None,
    ) -> tuple[
        OperationOutcome, SyscallResult | SyscallError, ShellExecutionInterval | None
    ]:
        async with self._coordinator.hold():
            state = await self._runtime.snapshot(context_id)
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
                held = self._runtime.resident_state(context_id)
                with bind_approval_grants(
                    self._approval_grants,
                    str(context_id),
                    leaf.permission_goal_epoch,
                    workspace=held.workspace_grants
                    if held.record.permission_goal_epoch == leaf.permission_goal_epoch
                    else (),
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
            current = self._runtime.resident_state(context_id).operations.get(
                operation_id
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
                self._runtime,
                ContextOwnedPermissions(
                    ContextLivePermissions(
                        context_id,
                        HeldPermissionLineage(
                            self._runtime, self._configurations, self._coordinator
                        ),
                    ),
                    self._coordinator,
                ),
                egress_open,
            ),
            isolation_released=boundary.isolation_released,
            upstream_proxy=self._upstream_proxy,
            task_environment=build_task_process_environment(
                host_environment=self._host_environment,
                host_execution=self._host_execution,
                task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                workdir=projection.workdir,
                runtime={},
                isolation_released=boundary.isolation_released,
            ),
        )

        async def authorize_open() -> ResolvedSecretArguments | None:
            async with current_file_policy() as policy:
                record = require_unstarted()
                configuration = self._configurations.resolve_lineage(policy.lineage)
                resolved = await self._resolve_secrets(call, configuration, policy)
                name = RECORD_SYSCALL_EXECUTION_STARTED
                command_id = derive_downstream_command_id(
                    record.request_message_id, name
                )
                await self._runtime.commands.submit_held(
                    context_id,
                    Command(
                        command_id=command_id,
                        name=name,
                        data=RecordSyscallExecutionStarted(
                            operation_id=operation_id,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                        ),
                    ),
                    deadline=self._runtime.new_deadline(),
                )
                return resolved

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
        if isinstance(completion, HandleCompletionWithError):
            return completion.status, completion.error, outcome.execution
        return completion.status, completion.result, outcome.execution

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

    async def settle(
        self,
        context_id: ContextId,
        origin: ContextShellLaunchOwner,
        operation_id: OperationId,
        status: OperationOutcome,
        payload: SyscallResult | SyscallError,
        *,
        execution: ShellExecutionInterval | None = None,
    ) -> OperationOutcome:
        async with self._coordinator.hold():
            state = await self._runtime.snapshot(context_id)
            record = state.operations.require(operation_id)
            if record.origin != origin:
                raise PermissionError(
                    "Shell settlement differs from its recorded origin"
                )
            if record.outcome is not None:
                return record.outcome
            name = terminal_syscall_command_name(
                operation_id=operation_id, status=status, terminal_payload=payload
            )
            await self._runtime.commands.submit_held(
                context_id,
                terminal_syscall_command(
                    operation_id=operation_id,
                    status=status,
                    terminal_payload=payload,
                    ready=None,
                    command_id=derive_downstream_command_id(
                        record.request_message_id, name
                    ),
                    occurred_at=self._runtime.command_time(),
                    shell_execution=execution,
                ),
                deadline=self._runtime.new_deadline(),
            )
            return status
