"""Compose Run-owned operations from native Context authorities."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_owned_operations import RunOwnedOperationPort
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import OperationOrigin
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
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
from perdura.infra.runtime.execution.context_network_admission import (
    ContextNetworkAdmission,
)
from perdura.infra.runtime.execution.live_step_context import RunOwnedOperationBuilder
from perdura.infra.runtime.execution.run_communication_operations import RunIMAdmission
from perdura.infra.runtime.execution.run_interaction_operations import (
    InteractionSupportPort,
)
from perdura.infra.runtime.execution.run_network_admission import RunNetworkAdmission
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    ResourceRegistrarPort,
    RunOperationAdmission,
    RunOperationCommands,
    RunOperationServices,
    RunOwnedOperationExecutor,
    SubmissionFileReader,
)
from perdura.infra.runtime.execution.run_webhook_network import (
    RunWebhookNetworkAdmission,
)
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.queries import ChannelHistoryResolution
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, StepId


class RunOperationFactoryContexts(
    ContextActorAccess, ContextRuntimeSnapshotPort, ContextExecutionReceipts, Protocol
):
    pass


def _never_open() -> bool:
    return False


@dataclass(frozen=True)
class NativeRunOwnedOperationBuilderFactory:
    goal_grants: GoalApprovalGrants
    requester_targets: RequesterApprovalTargets
    context_messages: ContextChannelSender
    activation: RunActivation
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
    submission_files: SubmissionFileReader
    file_sources: FileWatchAuthority
    interaction_support: InteractionSupportPort
    im_admission: RunIMAdmission
    instance_state: Callable[[], InstanceState]
    settings: SettingsUseCases
    public_base_url: str
    endpoint_limit: int
    deliveries_per_minute: int
    channel_history: ChannelHistoryResolution
    past_is_retrievable: bool

    def network_admission(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
        operation_origin: OperationCommunicationOrigin | None = None,
    ) -> NetworkPermissionAdmission:
        if activation != self.activation:
            raise ValueError("Network admission belongs to another Run activation")
        invocation = activation.run.invocation
        if (filesystem.context_id, filesystem.run_id) != (
            invocation.context_id,
            invocation.run_id,
        ):
            raise ValueError("Network admission requires its exact filesystem view")
        return RunNetworkAdmission(
            goal_grants=self.goal_grants,
            activation=activation,
            contexts=self.contexts,
            commands=self.commands,
            coordinator=self.coordinator,
            clock=self.clock,
            deadline_factory=self.deadline_factory,
            filesystem=filesystem,
            interaction_support=self.interaction_support,
            im_admission=self.im_admission,
            requester_targets=self.requester_targets,
            channel_history=self.channel_history,
            live_permissions=self.live_permissions_factory.for_run(activation),
            operation_origin=operation_origin,
            background=ContextNetworkAdmission(
                context_id=invocation.context_id,
                goal_grants=self.goal_grants,
                contexts=self.contexts,
                live_permissions=self.live_permissions_factory.for_context(
                    invocation.context_id
                ),
                resource_is_open=_never_open,
            ),
        )

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem_projection: ContextFilesystemProjection,
        sandbox_profile: SandboxProfile,
    ) -> RunOwnedOperationBuilder:
        if activation != self.activation:
            raise ValueError(
                "Run operation services belong to another admitted activation"
            )
        invocation = activation.run.invocation
        if (filesystem_projection.context_id, filesystem_projection.run_id) != (
            invocation.context_id,
            invocation.run_id,
        ):
            raise ValueError(
                "Run operation builder requires its exact filesystem capability"
            )
        live_permissions = self.live_permissions_factory.for_run(activation)

        def build(
            *,
            operation_id: OperationId,
            operation_origin: OperationOrigin,
            step_id: StepId,
            deadline: LocalDeadline,
            mailbox_handle_bindings: tuple[StepRuntimeMailboxHandleBinding, ...] = (),
        ) -> RunOwnedOperationPort:
            caller = ContextCaller(
                context_id=invocation.context_id,
                run_id=invocation.run_id,
                operation_id=operation_id,
            )
            return RunOwnedOperationExecutor(
                contexts=self.contexts,
                access=self.access,
                commands=self.commands,
                coordinator=self.coordinator,
                context_id=invocation.context_id,
                run_id=invocation.run_id,
                step_id=step_id,
                operation_id=operation_id,
                operation_origin=operation_origin,
                instance_root=instance_root,
                clock=self.clock,
                deadline_factory=self.deadline_factory,
                user_timezone=activation.settings.user_timezone,
                past_is_retrievable=self.past_is_retrievable,
                mailbox_handle_bindings=mailbox_handle_bindings,
                secret_backend=self.secret_backend,
                services=RunOperationServices(
                    requester_targets=self.requester_targets,
                    context_messages=self.context_messages,
                    filesystem_projection=filesystem_projection,
                    plugin_agent=self.plugin_agent,
                    resources=self.resources(invocation.context_id),
                    submission_files=self.submission_files,
                    file_sources=self.file_sources,
                    interaction_support=self.interaction_support,
                    live_permissions=live_permissions,
                    im_admission=self.im_admission,
                    instance_state=self.instance_state,
                    settings=self.settings,
                    webhook_network=RunWebhookNetworkAdmission(
                        caller=caller,
                        step_id=step_id,
                        activation=activation,
                        access=self.access,
                        coordinator=self.coordinator,
                        network_admission=self.network_admission(
                            activation=activation,
                            filesystem=filesystem_projection,
                            operation_origin=OperationCommunicationOrigin(
                                context_id=invocation.context_id,
                                run_id=invocation.run_id,
                                step_id=step_id,
                                operation_id=operation_id,
                                goal_epoch=activation.run.permission_goal_epoch,
                            ),
                        ),
                    ),
                    public_base_url=self.public_base_url,
                    endpoint_limit=self.endpoint_limit,
                    deliveries_per_minute=self.deliveries_per_minute,
                    channel_history=self.channel_history,
                    sandbox_profile=sandbox_profile,
                    configurations=self.configurations,
                ),
            )

        return build
