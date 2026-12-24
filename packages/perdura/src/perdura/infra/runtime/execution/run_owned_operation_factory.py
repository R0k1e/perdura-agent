"""Compose the operations of code from native Context authorities."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationOrigin
from perdura.abi.plugin.permission import LivePermissionResolver
from perdura.app.context_actor_access import ContextActorAccess
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_messages import ContextChannelSender
from perdura.app.context_execution_port import ContextExecutionReceipts
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextRuntimeSnapshotPort,
)
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.prepared_communication_targets import RequesterApprovalTargets
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.runtime.context_live_permissions import RunLivePermissionFactory
from perdura.infra.runtime.execution.operation_executor import (
    ResourceRegistrarPort,
    RunOperationAdmission,
    RunOperationCommands,
    RunOperationServices,
    RunOwnedOperationExecutor,
    SubmissionFileReader,
)
from perdura.infra.runtime.execution.run_communication_operations import RunIMAdmission
from perdura.infra.runtime.execution.run_interaction_operations import (
    InteractionSupportPort,
)
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)


class RunOperationFactoryContexts(
    ContextActorAccess, ContextRuntimeSnapshotPort, ContextExecutionReceipts, Protocol
):
    pass


@dataclass(frozen=True)
class CodeRunOperations:
    """The Host operations of the calls one resident code process makes."""

    factory: "NativeRunOwnedOperationBuilderFactory"
    context_id: ContextId
    security: RequestFlags
    instance_root: Path
    filesystem: ContextFilesystemProjection
    sandbox_profile: SandboxProfile
    user_timezone: str | None

    def __call__(
        self, operation_id: OperationId, origin: CodeRunOperationOrigin
    ) -> RunOwnedOperationExecutor:
        factory = self.factory
        return factory.executor(
            context_id=self.context_id,
            run_id=None,
            step_id=None,
            operation_id=operation_id,
            operation_origin=origin,
            instance_root=self.instance_root,
            filesystem=self.filesystem,
            sandbox_profile=self.sandbox_profile,
            user_timezone=self.user_timezone,
            live_permissions=factory.live_permissions_factory.for_code_run(
                self.context_id, self.security
            ),
        )


@dataclass(frozen=True)
class NativeRunOwnedOperationBuilderFactory:
    approval_grants: HostApprovalGrants
    requester_targets: RequesterApprovalTargets
    context_messages: ContextChannelSender
    contexts: RunOperationFactoryContexts
    access: RunOperationAdmission
    commands: RunOperationCommands
    coordinator: ContextAdmissionCoordinator
    configurations: ContextRuntimeQueries
    live_permissions_factory: RunLivePermissionFactory
    clock: Callable[[], OccurredAt]
    deadline_factory: Callable[[], LocalDeadline]
    secret_backend: SecretOperationPort
    plugin_agent: PluginAgentUseCasesPort
    resources: Callable[[ContextId], ResourceRegistrarPort]
    submission_files: SubmissionFileReader | None
    file_sources: FileWatchAuthority
    interaction_support: InteractionSupportPort
    im_admission: RunIMAdmission
    instance_state: Callable[[], InstanceState]
    settings: SettingsUseCases
    public_base_url: str
    endpoint_limit: int
    deliveries_per_minute: int

    def executor(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        step_id: StepId | None,
        operation_id: OperationId,
        operation_origin: OperationOrigin,
        instance_root: Path,
        filesystem: ContextFilesystemProjection,
        sandbox_profile: SandboxProfile,
        user_timezone: str | None,
        live_permissions: LivePermissionResolver,
        mailbox_handle_bindings: tuple[StepRuntimeMailboxHandleBinding, ...] = (),
    ) -> RunOwnedOperationExecutor:
        """The one executor of a recorded call, whichever origin made it."""

        return RunOwnedOperationExecutor(
            contexts=self.contexts,
            access=self.access,
            commands=self.commands,
            coordinator=self.coordinator,
            context_id=context_id,
            origin_run_id=run_id,
            origin_step_id=step_id,
            operation_id=operation_id,
            operation_origin=operation_origin,
            instance_root=instance_root,
            clock=self.clock,
            deadline_factory=self.deadline_factory,
            user_timezone=user_timezone,
            mailbox_handle_bindings=mailbox_handle_bindings,
            secret_backend=self.secret_backend,
            services=RunOperationServices(
                requester_targets=self.requester_targets,
                context_messages=self.context_messages,
                filesystem_projection=filesystem,
                plugin_agent=self.plugin_agent,
                resources=self.resources(context_id),
                submission_files=self.submission_files,
                file_sources=self.file_sources,
                interaction_support=self.interaction_support,
                live_permissions=live_permissions,
                im_admission=self.im_admission,
                instance_state=self.instance_state,
                settings=self.settings,
                public_base_url=self.public_base_url,
                endpoint_limit=self.endpoint_limit,
                deliveries_per_minute=self.deliveries_per_minute,
                sandbox_profile=sandbox_profile,
                configurations=self.configurations,
            ),
        )
