"""Pure production composition of one recorded live Step runtime."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.json import JsonValue
from perdura.abi.tool.handle_status import HandleStates, ReferenceState
from perdura.app.context_actor_access import (
    ContextActorAccess,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_runtime_queries import ContextRuntimeView
from perdura.app.recorded_step_decision import (
    RecordedStepInputResolver,
    UncommittedStepInputProvider,
)
from perdura.infra.persistence.context.layout import (
    context_store_root,
)
from perdura.infra.runtime.execution.live_step_execution import (
    LiveAgentStepExecution,
    StepRuntimePreparationResolver,
)
from perdura.infra.runtime.execution.python_value_syscall import (
    PythonValueSandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    MailboxHandleBindingReceiver,
    RecordedSandboxSyscallDispatcher,
    SandboxSyscallExecutor,
    step_operation_origin,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import (
    SandboxStepAdapter,
    SandboxStepProcess,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    NativeExecutionContextBuilder,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.handle_authorities import (
    CONTEXT_HANDLE_TYPE,
    DurableControlAuthority,
    DurableControlObservation,
)
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
)
from perdura.primitive.identities import ContextId, OccurredAt, RunId


@dataclass(frozen=True)
class UnavailableContextReadsUnknown:
    """An AgentHandle whose Context's owner cannot serve reads as unknown.

    The owner may serve again in a later Host lifetime, so the reference is
    neither present nor gone; the Run holding it keeps going, and a call
    through the Handle states which Context is down and why.
    """

    authority: DurableControlAuthority

    async def observe(
        self, identity: Mapping[str, JsonValue]
    ) -> DurableControlObservation | None:
        try:
            return await self.authority.observe(identity)
        except ContextRuntimeUnavailableError:
            return DurableControlObservation(
                data=dict(identity),
                states=HandleStates(reference=ReferenceState.UNKNOWN),
            )


def recorded_handle_authorities(
    access: ContextActorAccess,
    context_id: ContextId,
    run_id: RunId,
    *,
    user_timezone: str | None,
) -> dict[str, DurableControlAuthority]:
    """The kernel's Handle authorities as one recorded Step asks them."""

    authorities = context_state_durable_control_authorities(
        access, context_id, run_id, user_timezone=user_timezone, messages=access
    )
    return {
        **authorities,
        CONTEXT_HANDLE_TYPE: UnavailableContextReadsUnknown(
            authorities[CONTEXT_HANDLE_TYPE]
        ),
    }


class RecordedRuntimeQueries(Protocol):
    def runtime_for(self, configuration: ResolvedContext) -> ContextRuntimeView: ...


class StepInputProviderFactory(Protocol):
    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> UncommittedStepInputProvider: ...


class SandboxStepProcessFactory(Protocol):
    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
        execution_context_builder: NativeExecutionContextBuilder,
    ) -> SandboxStepProcess: ...


class SandboxSyscallExecutorFactory(Protocol):
    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> SandboxSyscallExecutor: ...


class StepRuntimePreparationResolverFactory(Protocol):
    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> StepRuntimePreparationResolver: ...


class RecordedLiveStepExecutionFactory:
    """Create one capability-minimal runtime for one committed Task attempt."""

    def __init__(
        self,
        *,
        goal_grants: GoalApprovalGrants,
        access: ContextActorAccess,
        input_provider_factory: StepInputProviderFactory,
        process_factory: SandboxStepProcessFactory,
        syscall_executor_factory: SandboxSyscallExecutorFactory,
        configurations: RecordedRuntimeQueries,
        clock: Callable[[], OccurredAt],
        step_runtime_preparation_factory: StepRuntimePreparationResolverFactory,
        decision_operation_timeout_seconds: float,
        compute_operation_timeout_seconds: float,
        compute_stop_grace_seconds: float,
        settlement_timeout_seconds: float,
        decision_completion_is_streaming: (
            Callable[[CommittedStepExecution], bool] | None
        ) = None,
    ) -> None:
        self._goal_grants = goal_grants
        self._access = access
        self._input_provider_factory = input_provider_factory
        self._process_factory = process_factory
        self._syscall_executor_factory = syscall_executor_factory
        self._configurations = configurations
        self._clock = clock
        self._step_runtime_preparation_factory = step_runtime_preparation_factory
        self._decision_operation_timeout_seconds = decision_operation_timeout_seconds
        self._compute_operation_timeout_seconds = compute_operation_timeout_seconds
        self._compute_stop_grace_seconds = compute_stop_grace_seconds
        self._settlement_timeout_seconds = settlement_timeout_seconds
        self._decision_completion_is_streaming = decision_completion_is_streaming

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> LiveAgentStepExecution:
        run = activation.run
        context_id, run_id = run.invocation.context_id, run.invocation.run_id
        selected = self._configurations.runtime_for(run.configuration)
        provider = self._input_provider_factory(
            instance_root=instance_root,
            activation=activation,
            filesystem=filesystem,
        )
        input_resolver = RecordedStepInputResolver(
            context_id=context_id,
            run_id=run_id,
            access=self._access,
            provider=provider,
            clock=self._clock,
            settlement_timeout_seconds=self._settlement_timeout_seconds,
        )
        syscall_executor = self._syscall_executor_factory(
            instance_root=instance_root,
            activation=activation,
            filesystem=filesystem,
        )
        process = self._process_factory(
            instance_root=instance_root,
            activation=activation,
            filesystem=filesystem,
            execution_context_builder=syscall_executor,
        )
        value_repository = FilesystemPythonValueRepository(
            context_store_root(instance_root, context_id)
        )
        process.bind_python_value_repository(value_repository)
        syscall_dispatcher = RecordedSandboxSyscallDispatcher(
            goal_grants=self._goal_grants,
            context_id=context_id,
            run_id=run_id,
            access=self._access,
            executor=syscall_executor,
            argument_normalizer=PythonValueSandboxSyscallArgumentNormalizer(
                repository=value_repository,
                transfer_reader=process,
                clock=self._clock,
            ),
            visible_tool_owner=lambda tool_name: selected.registry.resolve_visible_tool_result_owner(
                tool_name
            ),
            result_authority=selected.registry.resolve_callable_result_authority,
            secret_parameters=selected.registry.resolve_syscall_secret_parameters,
            callable_documentation=selected.registry.resolve_callable_documentation,
            hook_registry=selected.registry.hook_registry,
            clock=self._clock,
            origin_resolver=step_operation_origin,
            value_repository=value_repository,
        )
        return LiveAgentStepExecution(
            goal_grants=self._goal_grants,
            run=run,
            handle_classes=selected.registry.handle_classes,
            input_resolver=input_resolver,
            sandbox=SandboxStepAdapter(
                process,
                context_id=context_id,
                run_id=run_id,
                value_repository=value_repository,
                clock=self._clock,
                compute_stop_grace_seconds=self._compute_stop_grace_seconds,
                private_root=filesystem.shared_root,
            ),
            syscall_handler=syscall_dispatcher,
            mailbox_handle_binding_consumer=(
                syscall_executor.bind_mailbox_handles
                if isinstance(syscall_executor, MailboxHandleBindingReceiver)
                else None
            ),
            step_runtime_preparation=self._step_runtime_preparation_factory(
                instance_root=instance_root,
                activation=activation,
                filesystem=filesystem,
            ),
            context_state=self._access,
            handle_authorities=recorded_handle_authorities(
                self._access,
                context_id,
                run_id,
                user_timezone=activation.settings.user_timezone,
            ),
            resource_authority_index=selected.resource_authority_index,
            clock=self._clock,
            decision_operation_timeout_seconds=self._decision_operation_timeout_seconds,
            compute_operation_timeout_seconds=self._compute_operation_timeout_seconds,
            decision_completion_is_streaming=self._decision_completion_is_streaming,
            eager_mcp_kernel=syscall_executor,
            continue_pre_effect=syscall_dispatcher,
        )


__all__ = [
    "RecordedLiveStepExecutionFactory",
    "SandboxStepProcessFactory",
    "SandboxSyscallExecutorFactory",
    "StepInputProviderFactory",
    "StepRuntimePreparationResolverFactory",
]
