"""Production constructors for the recorded live-Step runtime boundaries."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextOperationPort
from perdura.abi.execution.network import (
    TaskEgressUpstreamProxy,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.abi.execution.sandbox import (
    SandboxProfile,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    WorkItemGoalBinding,
)
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.email import EmailConnectionLifecyclePort, EmailOperationPort
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewaySessionLifecyclePort,
    IMOperationPort,
)
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.permission import LivePermissionResolver
from perdura.abi.plugin.provider import ProviderCapability
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.runtime_config_binding import RuntimeConfigResolver
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
)
from perdura.infra.runtime.execution.live_step_context import (
    LiveStepKernelContextFactory,
    PackageMcpServerResolver,
    RunOwnedOperationBuilder,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimeResolver
from perdura.infra.runtime.execution.network_routes import (
    RunSessionNetworkRouteResolver,
    no_run_session_network_routes,
)
from perdura.infra.runtime.execution.provider_session_ownership import (
    RuntimeProviderSessionOwnership,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
)
from perdura.infra.runtime.execution.run_network_admission import (
    RunNetworkAdmissionFactory,
)
from perdura.infra.runtime.execution.sandbox_launch import (
    RunSandboxProfileResolver,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.infra.runtime.sandbox.network_egress import (
    TaskEgressAuthority,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import (
    handle_name_bindings,
    inbox_communication_messages,
    load_agent_definition,
    parent_previews,
    project_agent_definition,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.handle_result_bindings import handle_result_bindings
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.runtime_projection import explicit_run_security
from perdura.primitive.identities import OperationId, StepId


class RunRuntimeConfigResolverFactory(Protocol):
    def __call__(self, *, activation: RunActivation) -> RuntimeConfigResolver: ...


class RunMemoryRuntimeResolverFactory(Protocol):
    def __call__(self, *, activation: RunActivation) -> MemoryRuntimeResolver: ...


class RunReadonlyRootResolver(Protocol):
    def __call__(
        self, *, instance_root: Path, activation: RunActivation
    ) -> tuple[Path, ...]: ...


class RunOwnedOperationBuilderFactory(Protocol):
    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem_projection: ContextFilesystemProjection,
        sandbox_profile: SandboxProfile,
    ) -> RunOwnedOperationBuilder: ...


class RunPackageMcpServerResolverFactory(Protocol):
    def __call__(self, *, activation: RunActivation) -> PackageMcpServerResolver: ...


class RunGatewaySessionResolver(Protocol):
    def __call__(self, *, activation: RunActivation) -> GatewaySessionLifecyclePort: ...


class RunIMOperationResolver(Protocol):
    def __call__(self, *, activation: RunActivation) -> IMOperationPort: ...


@dataclass(frozen=True)
class DirectVfsSyscallExecutorFactory:
    """Bind the selected Run runtime to the sole request-scoped VFS crossing."""

    task_dotenv: CapturedTaskDotenv

    configurations: ContextRuntimeQueries
    filesystem_views: NativeFilesystemViews
    sandbox_profile_resolver: RunSandboxProfileResolver
    runtime_config_resolver_factory: RunRuntimeConfigResolverFactory
    memory_runtime_resolver_factory: RunMemoryRuntimeResolverFactory
    readonly_root_resolver: RunReadonlyRootResolver
    active_model_metadata_reader: Callable[[str], SelectedProviderModelMetadata | None]
    run_owned_operation_builder_factory: RunOwnedOperationBuilderFactory
    network_admission_factory: RunNetworkAdmissionFactory
    context_operations: ContextOperationPort
    live_permissions_factory: Callable[
        [RunActivation, SandboxProfile], LivePermissionResolver
    ]
    gateway_sessions: RunGatewaySessionResolver
    email_connections: EmailConnectionLifecyclePort
    email_operations: EmailOperationPort
    im_operations: RunIMOperationResolver
    process_boundary: ResolvedProcessBoundary
    host_environment: HostExecutionSnapshot
    security_config: SecurityConfig
    task_egress_upstream_proxy: TaskEgressUpstreamProxy | None
    package_mcp_server_resolver_factory: RunPackageMcpServerResolverFactory
    run_session_network_route_resolver: RunSessionNetworkRouteResolver = (
        no_run_session_network_routes
    )

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> BoundVfsSyscallExecutor:
        invocation = activation.run.invocation
        context_id, run_id = invocation.context_id, invocation.run_id
        environment_root = context_environment_root(instance_root, context_id)
        media_inputs_root = context_media_inputs_root(instance_root, context_id)
        projection = filesystem
        if (projection.context_id, projection.run_id) != (context_id, run_id):
            raise ValueError("VFS filesystem belongs to another Run")
        routes = self.run_session_network_route_resolver(activation=activation)
        process_boundary = resolve_boundary_for_mode(
            self.process_boundary,
            activation.sandbox,
        )
        compiled = self.sandbox_profile_resolver(
            activation=activation,
            projection=projection,
            runtime_root=context_runtime_root(instance_root, context_id),
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            constructor_private_tmp=process_boundary.kind is ProcessBoundaryKind.BWRAP
            and not process_boundary.isolation_released,
            isolation_released=process_boundary.isolation_released,
        )

        profile = compiled.profile

        environment = build_task_process_environment(
            host_environment=self.host_environment,
            host_execution=self.security_config.host_execution,
            task_dotenv=self.task_dotenv,
            workdir=projection.workdir,
            runtime={},
            isolation_released=process_boundary.isolation_released,
        )
        chain = contribution_owner_chain(
            context_lineage=tuple(
                item.context_id for item in activation.run.configuration.lineage
            )
        )
        selected = self.configurations.runtime_for(activation.run.configuration)

        def resolve_provider_capability(
            provider_name: str,
        ) -> ProviderCapability | None:
            return selected.registry.provider_registry.resolve_capability(
                provider_name, chain=chain
            )

        model_id = (
            activation.run.driver.model_id or activation.settings.default_model_id
        )
        live_permissions = self.live_permissions_factory(activation, profile)

        def network_egress(
            operation_id: OperationId, step_id: StepId
        ) -> TaskEgressAuthority:
            return TaskEgressAuthority(
                admission=self.network_admission_factory(
                    activation=activation,
                    filesystem=projection,
                    operation_origin=OperationCommunicationOrigin(
                        context_id=context_id,
                        run_id=run_id,
                        step_id=step_id,
                        operation_id=operation_id,
                        goal_epoch=activation.run.permission_goal_epoch,
                    ),
                ),
                task_environment=environment,
                isolation_released=process_boundary.isolation_released,
                upstream_proxy=self.task_egress_upstream_proxy,
            )

        @asynccontextmanager
        async def current_file_policy() -> AsyncIterator[CurrentFilePolicy]:
            async with self.configurations.current_lineage(context_id) as lineage:
                leaf = lineage.nodes[-1]
                overlay = explicit_run_security(activation.run.configuration)
                lineage = lineage.model_copy(update=overlay.model_dump())
                yield CurrentFilePolicy(
                    instance_id=activation.file_policy.instance_id,
                    context_id=leaf.context_id,
                    goal_epoch=leaf.permission_goal_epoch,
                    lineage=lineage,
                    agent_root=projection.shared_root,
                    workspace_root=projection.workdir,
                    personal_root=projection.user_root,
                    home=Path.home(),
                )

        def execution_profile(policy: CurrentFilePolicy):
            return self.sandbox_profile_resolver(
                activation=activation.model_copy(update={"file_policy": policy}),
                projection=projection,
                runtime_root=context_runtime_root(instance_root, context_id),
                environment_root=environment_root,
                media_inputs_root=media_inputs_root,
                constructor_private_tmp=process_boundary.kind
                is ProcessBoundaryKind.BWRAP
                and not process_boundary.isolation_released,
                isolation_released=process_boundary.isolation_released,
            )

        def publication_profile(policy: CurrentFilePolicy) -> SandboxProfile:
            return self.sandbox_profile_resolver.publication_profile(
                activation=activation.model_copy(update={"file_policy": policy}),
                projection=projection,
                runtime_root=context_runtime_root(instance_root, context_id),
                environment_root=environment_root,
                media_inputs_root=media_inputs_root,
            )

        context_factory = LiveStepKernelContextFactory(
            filesystem_views=self.filesystem_views,
            file_policy_resolver=current_file_policy,
            execution_profile_resolver=execution_profile,
            publication_profile_resolver=publication_profile,
            context_id=context_id,
            run_id=run_id,
            context_lineage=tuple(
                item.context_id for item in activation.run.configuration.lineage
            ),
            workspace_context_id=activation.run.configuration.workspace_id,
            workdir=projection.workdir,
            private_root=projection.shared_root,
            filesystem_projection=projection,
            runtime_root=context_runtime_root(instance_root, context_id),
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            shared_dir=projection.shared_root,
            effective_sandbox_profile=profile,
            process_boundary=process_boundary,
            settings=activation.settings,
            active_model_metadata=None
            if model_id is None
            else self.active_model_metadata_reader(model_id),
            provider_capability_resolver=resolve_provider_capability,
            provider_session_ownership=RuntimeProviderSessionOwnership(
                index=selected.resource_authority_index, chain=chain
            ),
            live_permissions=live_permissions,
            tool_docs_snapshot=selected.registry.build_context_tool_docs_snapshot(
                activation.run.configuration
            ),
            input_resource_ids=(),
            readonly_resource_roots=tuple(
                dict.fromkeys(
                    (
                        *self.readonly_root_resolver(
                            instance_root=instance_root, activation=activation
                        ),
                        projection.reference_inputs_root,
                    )
                )
            ),
            pending_signals=frozenset(),
            runtime_config_resolver=self.runtime_config_resolver_factory(
                activation=activation
            ),
            package_mcp_server_resolver=self.package_mcp_server_resolver_factory(
                activation=activation
            ),
            memory_runtime_resolver=self.memory_runtime_resolver_factory(
                activation=activation
            ),
            run_owned_operation_builder=self.run_owned_operation_builder_factory(
                instance_root=instance_root,
                activation=activation,
                filesystem_projection=projection,
                sandbox_profile=profile,
            ),
            context_operations=self.context_operations,
            gateway_sessions=self.gateway_sessions(activation=activation),
            email_connections=self.email_connections,
            email_operations=self.email_operations,
            im_operations=self.im_operations(activation=activation),
            network_egress_factory=network_egress,
            task_session_controlled_routes=routes.controlled,
        )
        return BoundVfsSyscallExecutor(
            dispatcher=selected.dispatcher, context_factory=context_factory
        )


class ToolDocsSnapshotResolver(Protocol):
    def __call__(
        self, state: ContextState, step: StepProjection
    ) -> ToolDocsSnapshot: ...


class DataPlaneResolver(Protocol):
    async def __call__(
        self,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> tuple[AgentDataPlane, DashboardAssemblyFacts]: ...


class MessageMemoryRecallResolver(Protocol):
    async def __call__(
        self,
        state: ContextState,
        step: StepProjection,
        messages: tuple[AgentVisibleMessage, ...],
    ) -> tuple[AgentVisibleMessage, ...]: ...


class ExcludedGuideOwnersResolver(Protocol):
    def __call__(self, state: ContextState, step: StepProjection) -> frozenset[str]: ...


class ContextAgentProjectionResolver:
    """One Run's projections use its exact frozen Plugin runtime."""

    def __init__(
        self,
        *,
        run: RunRecord,
        handle_classes: HandleClassRegistry,
        tool_docs_snapshot_resolver: ToolDocsSnapshotResolver,
        data_plane_resolver: DataPlaneResolver,
        message_memory_recall_resolver: MessageMemoryRecallResolver,
        guide_registry: MessageGuideContributionRegistry,
        excluded_guide_owners_resolver: ExcludedGuideOwnersResolver,
        step_compute_seconds: float,
    ) -> None:
        self._bound_run = run
        self._handle_classes = handle_classes
        self._definition = load_agent_definition(
            step_compute_seconds=step_compute_seconds
        )
        self._tool_docs_snapshot_resolver = tool_docs_snapshot_resolver
        self._data_plane_resolver = data_plane_resolver
        self._message_memory_recall_resolver = message_memory_recall_resolver
        self.guide_registry = guide_registry
        self._excluded_guide_owners_resolver = excluded_guide_owners_resolver

    def _require_run(self, state: ContextState, step: StepProjection) -> RunRecord:
        invocation = self._bound_run.invocation
        if (state.record.context_id, step.context_id, step.run_id) != (
            invocation.context_id,
            invocation.context_id,
            invocation.run_id,
        ):
            raise ValueError(
                "Agent projection requires its exact Context, Run and Step"
            )
        run = state.run(step.run_id)
        if run.configuration != self._bound_run.configuration:
            raise ValueError("An admitted Run cannot replace its frozen configuration")
        return run

    def excluded_guide_owners(
        self, *, state: ContextState, step: StepProjection
    ) -> frozenset[str]:
        self._require_run(state, step)
        return self._excluded_guide_owners_resolver(state, step)

    def definition(
        self, *, state: ContextState, step: StepProjection
    ) -> AgentDefinition:
        self._require_run(state, step)
        definition = self._definition
        return project_agent_definition(
            base_instructions=definition.base_instructions,
            capability_instruction=definition.capability_instruction,
            tool_docs_snapshot=self._tool_docs_snapshot_resolver(state, step),
            module_order=definition.module_order,
            taught_passages=definition.taught_passages,
        )

    def context(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> AgentViewContext:
        run = self._require_run(state, step)
        if (filesystem.context_id, filesystem.run_id) != (step.context_id, step.run_id):
            raise ValueError(
                "Agent projection requires its exact filesystem capability"
            )
        messages = inbox_communication_messages(state, step)
        snapshot = self._tool_docs_snapshot_resolver(state, step)
        source_context = state.record.parent_context_id
        return AgentViewContext(
            viewer_role=state.record.layer,
            handle_names=handle_name_bindings(state),
            bounded_parent_previews=parent_previews(state, messages),
            handle_results=handle_result_bindings(
                state, step, snapshot, self._handle_classes
            ),
            timezone_policy=TimezonePolicy(user_timezone=settings.user_timezone),
            tool_docs_snapshot=snapshot,
            endpoint_authorities=state.communication.endpoint_authority_bindings(),
            viewer_endpoint_id=run.responsible_endpoint_id,
            requester_endpoint_id=None
            if source_context is None
            else context_endpoint_id(source_context),
            work_item_goals=tuple(
                WorkItemGoalBinding(
                    work_item_id=str(item.work_item_id),
                    goal=item.goal,
                    context_id=str(item.context_id),
                    is_open=not item.phase.is_terminal,
                )
                for item in state.work.items
            ),
        )

    async def data_plane(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> tuple[AgentDataPlane, DashboardAssemblyFacts]:
        self._require_run(state, step)
        if (filesystem.context_id, filesystem.run_id) != (step.context_id, step.run_id):
            raise ValueError("Data Plane requires its exact filesystem capability")
        return await self._data_plane_resolver(state, step, filesystem, settings)

    async def recall_message_memory(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        messages: tuple[AgentVisibleMessage, ...],
    ) -> tuple[AgentVisibleMessage, ...]:
        self._require_run(state, step)
        return await self._message_memory_recall_resolver(state, step, messages)

    def __call__(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> AgentViewContext:
        return self.context(
            state=state, step=step, filesystem=filesystem, settings=settings
        )


__all__ = [
    "ContextAgentProjectionResolver",
    "DataPlaneResolver",
    "DirectVfsSyscallExecutorFactory",
    "ExcludedGuideOwnersResolver",
    "MessageMemoryRecallResolver",
    "ToolDocsSnapshotResolver",
]
