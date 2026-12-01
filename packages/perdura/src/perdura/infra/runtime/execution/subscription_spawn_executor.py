"""Dispatch committed timer occurrences through the registered persistent shell."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePath

import anyio
from anyio.abc import TaskGroup
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import build_syscall_error
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
from perdura.abi.execution.sandbox_policy import (
    allow_covers,
    command_text,
    kind_boundary,
    path_is_protected,
)
from perdura.abi.execution.syscall import (
    EventOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import SpawnActionSpec
from perdura.abi.plugin.interaction_intent import InteractionIntent
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionUnavailableError,
    SubscriptionAction,
    SubscriptionSourceKind,
)
from perdura.abi.plugin.permission_presentation import leaving_title
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    declared_secret_leaves,
    fill_secret_leaves,
    leaves_secret_names,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import SecretNotBoundError
from perdura.abi.plugin.shell_denial import SHELL_BOUNDARY_DENIED
from perdura.abi.plugin.shell_runtime import (
    ContextShellLaunchOwner,
    ShellReceiverReleaseUncertain,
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
from perdura.app.syscall_reconciliation import settle_lost_outcome_as_unknown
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
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
)
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.communication.queries import (
    context_operator_channel,
    denied_permission_request,
    pending_permission_request,
)
from perdura.kernel.context.events.models import EventFired, SpawnFireReference
from perdura.kernel.context.events.spawn import (
    spawn_identity,
    spawn_is_claimable,
    spawn_operation_id,
    spawn_request,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.permissions import (
    GoalApprovalGrants,
    bind_allow_once_goal,
    grant_scope_options,
)
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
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
    CommandName,
    ContextId,
    OperationId,
)
from pydantic import TypeAdapter

_BACKGROUND_SHELL_WIDTH = 4


@dataclass(frozen=True)
class _Attempt:
    context_id: ContextId
    origin: EventOperationOrigin
    action: SpawnActionSpec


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
        goal_grants: GoalApprovalGrants,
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
        self._goal_grants = goal_grants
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
        subscription = (
            str(origin.subscription_id)
            if isinstance(origin, EventOperationOrigin)
            else None
        )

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
                with bind_allow_once_goal(
                    self._goal_grants,
                    str(context_id),
                    leaf.permission_goal_epoch,
                    reads_subscription=subscription,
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
                        # A scheduled command reads the goal's task grants
                        # and the Allow once answered on its own card.
                        granted=()
                        if subscription is None
                        else self._goal_grants.subscription_entries(
                            str(context_id), leaf.permission_goal_epoch, subscription
                        ),
                        subscription_id=subscription,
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
                self._goal_grants,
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
                subscription=subscription,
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
        self, configuration: ResolvedContext, context_id: ContextId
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

    async def ask_for_refused_access(
        self,
        context_id: ContextId,
        origin: EventOperationOrigin,
        action: SpawnActionSpec,
        status: OperationOutcome,
        payload: SyscallResult | SyscallError,
    ) -> None:
        """Raise one card for the access a scheduled command's firing was refused.

        The firing has already settled: failed, or succeeded with what was
        refused along the way. The live policy decides which refused
        requirements a person can still grant. A card already pending for
        that subscription and access, or a denial of it in this goal, raises
        no new card.
        """

        candidates = _refused_requirements(status, payload)
        if not candidates:
            return
        async with self._coordinator.hold():
            state = await self._runtime.snapshot(context_id)
            record = state.events.get(origin.subscription_id)
            channel = context_operator_channel(state.communication, context_id)
            sender = state.record.responsible_endpoint_id
            if (
                record is None
                or record.cancelled
                or channel is None
                or sender is None
                or state.record.lifecycle is not ContextLifecycle.OPEN
            ):
                return
            configuration = await self._configurations.configuration_for_held(state)
            projection = self._filesystems.context_projection_held(configuration)
            async with self._configurations.current_lineage(context_id) as lineage:
                epoch = lineage.nodes[-1].permission_goal_epoch
                policy = CurrentFilePolicy(
                    instance_id=LOCAL_INSTANCE_ID,
                    context_id=context_id,
                    goal_epoch=epoch,
                    lineage=lineage,
                    agent_root=projection.shared_root,
                    workspace_root=projection.workdir,
                    personal_root=projection.user_root,
                    home=Path.home(),
                    granted=self._goal_grants.subscription_entries(
                        str(context_id), epoch, str(origin.subscription_id)
                    ),
                    subscription_id=str(origin.subscription_id),
                )
                decision = policy.resolve(candidates)
                if not decision.missing or decision.structural:
                    return
                missing = tuple(
                    requirement
                    for requirement in decision.missing
                    if pending_permission_request(
                        state.communication,
                        context_id=context_id,
                        goal_epoch=epoch,
                        requirement=requirement,
                        subscription_id=origin.subscription_id,
                    )
                    is None
                    and denied_permission_request(
                        state.communication,
                        context_id=context_id,
                        goal_epoch=epoch,
                        requirement=requirement,
                        subscription_id=origin.subscription_id,
                    )
                    is None
                )
                if not missing:
                    return
                asks = decision.asks
                options = grant_scope_options(lineage, asks, home=Path.home())
            display = SubscriptionAction(
                source=SubscriptionSourceKind.SCHEDULED_COMMAND,
                target=command_text(action.call.command),
                subscription=record.subscription.name or str(origin.subscription_id),
            )
            request = ApprovalRequest(
                intent=InteractionIntent.APPROVAL,
                title=leaving_title(asks, display),
                permissions=(
                    PermissionRequest(
                        requirements=missing,
                        reason=", ".join(kind_boundary(item.kind) for item in asks),
                        boundaries=tuple(dict.fromkeys(item.kind for item in asks)),
                        action=display,
                    ),
                ),
                goal_epoch=epoch,
                always_allow=asks,
                scope_options=tuple(
                    option
                    for option in options
                    if any(allow_covers(option, item) for item in asks)
                ),
            )
            command_id = derive_downstream_command_id(
                origin.fired_message_id, ASK_REFUSED_ACCESS
            )
            post = PostCommunicationMessage(
                channel_id=channel.definition.channel_id,
                sender_endpoint_id=sender,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=context_id,
                    run_id=None,
                    subscription_id=origin.subscription_id,
                    request=request,
                ),
                attachments=(),
                message_id=derive_message_id(command_id, 0),
                occurred_at=self._runtime.command_time(),
                reply_to=None,
                origin=None,
            )
            await self._runtime.commands.submit_held(
                context_id,
                Command(
                    command_id=command_id,
                    name=ADMIT_PERMISSION_APPROVAL,
                    data=AdmitPermissionApproval(context_id=context_id, post=post),
                ),
                deadline=self._runtime.new_deadline(),
            )


ASK_REFUSED_ACCESS = CommandName("event.ask_refused_access")


def _refused_requirements(
    status: OperationOutcome, payload: SyscallResult | SyscallError
) -> tuple[PermissionRequirement, ...]:
    """The requirements one firing names as refused, in the order it names them.

    A failed firing's permission refusal names them canonically. A shell
    boundary keeps its evidence on the failure of a command that did not exit
    0 and on the result of one that did, under the same keys: each canonical
    refusal names its requirements, and a path the sandbox refused a write of
    names a write of that exact Host path; the live policy then decides
    whether it is a leaving a person can grant.
    """

    if status is OperationOutcome.FAILED and isinstance(payload, SyscallError):
        details = payload.details
        boundary = payload.code == SHELL_BOUNDARY_DENIED
    elif status is OperationOutcome.SUCCEEDED and isinstance(payload, SyscallResult):
        details = payload.value
        boundary = True
    else:
        return ()
    if not isinstance(details, dict):
        return ()
    found: list[PermissionRequirement] = []
    raw = details.get("requirements")
    if isinstance(raw, list):
        found.extend(_REQUIREMENTS.validate_python(raw))
    if boundary:
        for refusal in _PERMISSION_REFUSALS.validate_python(
            details.get("permission_refusals") or ()
        ):
            found.extend(refusal.to_exception().requirements)
        path = details.get("denied_path")
        if (
            isinstance(path, str)
            and PurePath(path).is_absolute()
            and not path_is_protected(
                PurePath(path), home=Path.home(), instance_private_root=None
            )
        ):
            found.append(
                PermissionRequirement(
                    object=FilesystemPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        namespace=FilesystemNamespace.HOST,
                        owner_context_id=None,
                        path=path,
                        extent=FilesystemObjectExtent.EXACT,
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
            )
    return tuple(dict.fromkeys(found))


_REQUIREMENTS = TypeAdapter(tuple[PermissionRequirement, ...])
_PERMISSION_REFUSALS = TypeAdapter(tuple[PermissionRefusal, ...])


class SubscriptionSpawnExecutor:
    def __init__(
        self,
        *,
        runtime: ContextHostRuntime,
        coordinator: ContextAdmissionCoordinator,
        shell: ContextShellExecutor,
    ) -> None:
        self._runtime = runtime
        self._coordinator = coordinator
        self._shell = shell
        self._capacity = anyio.CapacityLimiter(_BACKGROUND_SHELL_WIDTH)
        self._dispatching: set[ContextId] = set()
        self._advanced: set[ContextId] = set()

    def reconcile(self, context_id: ContextId, children: TaskGroup) -> None:
        self._advanced.add(context_id)
        if context_id not in self._dispatching:
            self._dispatching.add(context_id)
            children.start_soon(self._dispatch, context_id, children)

    async def _dispatch(self, context_id: ContextId, children: TaskGroup) -> None:
        try:
            while context_id in self._advanced:
                self._advanced.remove(context_id)
                while await self._eligible(context_id) is not None:
                    if not await self._handoff(context_id, children):
                        break
        finally:
            self._dispatching.remove(context_id)
            self._advanced.discard(context_id)

    async def _handoff(self, context_id: ContextId, children: TaskGroup) -> bool:
        token = object()
        await self._capacity.acquire_on_behalf_of(token)
        handed_off = False
        try:
            async with self._coordinator.hold():
                attempt = await self._eligible(context_id)
                if attempt is None:
                    return False
                await self._claim(attempt)
            children.start_soon(self._execute, attempt, token)
            handed_off = True
            return True
        finally:
            if not handed_off:
                self._capacity.release_on_behalf_of(token)

    async def _eligible(self, context_id: ContextId) -> _Attempt | None:
        state = await self._runtime.current(context_id)
        if state.record.lifecycle is not ContextLifecycle.OPEN or state.record.paused:
            return None
        selected = None
        position = None
        for subscription in state.events.subscriptions:
            action = subscription.subscription.action
            fire_id = subscription.pending_spawn_fire_id
            if not isinstance(action, SpawnActionSpec) or fire_id is None:
                continue
            origin = EventOperationOrigin(
                subscription_id=subscription.subscription.subscription_id,
                fired_message_id=fire_id,
            )
            if not spawn_is_claimable(subscription, origin):
                continue
            fact = await self._runtime.get_message(context_id, fire_id)
            if fact is None:
                raise RuntimeError(
                    "Sorted pending Spawn has no committed timer occurrence"
                )
            at, _, message = fact
            fire = message.data
            if (
                not isinstance(fire, EventFired)
                or fire.subscription_id != origin.subscription_id
                or not isinstance(fire.action, SpawnFireReference)
                or not fire.action.selected
                or fire.action.registration_id != subscription.registered_message_id
            ):
                raise RuntimeError(
                    "Pending Spawn differs from its committed timer occurrence"
                )
            if position is None or at < position:
                selected, position = _Attempt(context_id, origin, action), at
        return selected

    async def _claim(self, attempt: _Attempt) -> None:
        context_id, origin, action = attempt.context_id, attempt.origin, attempt.action
        await self._shell.record_request(
            context_id,
            origin,
            spawn_operation_id(context_id, origin),
            spawn_request(context_id, origin, action),
            derive_downstream_command_id(
                origin.fired_message_id, RECORD_SYSCALL_REQUEST
            ),
        )

    async def _execute(self, attempt: _Attempt, token: object) -> None:
        operation_id = spawn_operation_id(attempt.context_id, attempt.origin)
        execution = None
        try:
            try:
                status, payload, execution = await self._shell.launch_one(
                    attempt.context_id,
                    attempt.origin,
                    operation_id,
                    spawn_identity(attempt.context_id, attempt.origin, attempt.action),
                    attempt.action.call,
                    lambda: self._require_unstarted(attempt),
                )
            except anyio.get_cancelled_exc_class():
                with anyio.CancelScope(shield=True):
                    await self._cancel_interrupted(attempt)
                raise
            except ShellReceiverReleaseUncertain:
                verdict = settle_lost_outcome_as_unknown(operation_id)
                status, payload = verdict.status, verdict.error
            except Exception as error:
                status = OperationOutcome.FAILED
                payload = permission_failure(
                    error, operation_id=operation_id
                ) or build_syscall_error(
                    error,
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("shell_invocation_failed"),
                    summary="The scheduled shell invocation could not start",
                    agent_sentence="The scheduled shell invocation could not start.",
                    details={"exception_type": type(error).__name__},
                )
            with anyio.CancelScope(shield=True):
                await self._shell.settle(
                    attempt.context_id,
                    attempt.origin,
                    operation_id,
                    status,
                    payload,
                    execution=execution,
                )
            # The firing keeps the outcome its exit status gave it; the person
            # is asked for what it was refused, and later firings use the
            # answer.
            try:
                await self._shell.ask_for_refused_access(
                    attempt.context_id, attempt.origin, attempt.action, status, payload
                )
            except Exception as error:
                logger.opt(exception=error).warning(
                    "A refused scheduled command could not raise its card; "
                    "context_id={} subscription_id={}",
                    attempt.context_id,
                    attempt.origin.subscription_id,
                )
        finally:
            self._capacity.release_on_behalf_of(token)

    def _require_unstarted(self, attempt: _Attempt) -> OperationRecord:
        state = self._runtime.resident_state(attempt.context_id)
        origin = attempt.origin
        operation_id = spawn_operation_id(attempt.context_id, origin)
        subscription = state.events.require(origin.subscription_id)
        record = state.operations.require(operation_id)
        if (
            state.record.lifecycle is not ContextLifecycle.OPEN
            or state.record.paused
            or subscription.cancelled
            or subscription.spawn_hold is not None
            or subscription.active_spawn_operation_id != operation_id
            or record.phase is not OperationPhase.REQUEST_COMMITTED
            or record.origin != origin
        ):
            raise OperationRefused(
                "The scheduled shell invocation lost its launch authority."
            )
        return record

    async def _cancel_interrupted(self, attempt: _Attempt) -> None:
        status = OperationOutcome.CANCELLED
        payload = SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("shell_invocation_cancelled"),
            developer=DeveloperDiagnostic(
                summary="The scheduled shell invocation was stopped"
            ),
            agent_sentence="The scheduled shell invocation was stopped.",
            details={},
        )
        await self._shell.settle(
            attempt.context_id,
            attempt.origin,
            spawn_operation_id(attempt.context_id, attempt.origin),
            status,
            payload,
        )
