"""Immutable host capabilities for one sandbox syscall in one committed Step."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.execution.context import (
    ExecutionSettings,
    FilesystemCreationPort,
    FilesystemSourcePort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.context_operations import ContextOperationPort
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.effect_admission import (
    EffectClaim,
    PreparedEffectAdmission,
)
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.network import (
    NetworkEgressPort,
    TaskSessionControlledEgressRoute,
)
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.run_owned_operations import RunOwnedOperationPort
from perdura.abi.execution.sandbox import (
    SandboxProfile,
)
from perdura.abi.execution.syscall import (
    OperationOrigin,
    OperationRecord,
    SyscallRequest,
)
from perdura.abi.execution.verified_route import (
    GrantedObject,
    VerifiedRoute,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.email import (
    EmailConnectionLifecyclePort,
    EmailOperationPort,
    EmailOutboundIntent,
    EmailOutboundQueuedReceipt,
)
from perdura.abi.plugin.file_shown import FileShowDetection
from perdura.abi.plugin.gateway import GatewaySessionLifecyclePort, IMOperationPort
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemObjectExtent,
    FilesystemRefusalAliases,
    LivePermissionResolver,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.abi.plugin.provider import (
    ProviderCapability,
    ProviderCapabilityResolver,
)
from perdura.abi.plugin.runtime_settings import (
    PackageMcpServer,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.infra.runtime.execution.host_execution_file_admission import (
    CurrentFilePolicyResolver,
    HostExecutionFileAdmission,
    filesystem_refusal_error,
)
from perdura.infra.runtime.execution.provider_owned_tool_effects import (
    ProviderSessionOwnership,
)
from perdura.infra.runtime.filesystem_grant import (
    grant_filesystem_route,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HostFilesystemResources,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    ResourceId,
    RunId,
    StepId,
)
from returns.result import Success


class RuntimeConfigResolver(Protocol):
    async def __call__(self, plugin_name: str) -> ToolRuntimeConfigServicePort: ...


class PackageMcpServerResolver(Protocol):
    def __call__(self) -> Awaitable[tuple[PackageMcpServer, ...]]: ...


class MemoryRuntimeResolver(Protocol):
    """Exact Context memory providers and current access for this Run."""

    @property
    def owners(self) -> tuple[ContextId, ...]: ...
    async def authorize(self, owner: ContextId, access: FileAccess) -> None: ...
    def __call__(self, owner: ContextId) -> MemoryRuntime | None: ...


class RunOwnedOperationBuilder(Protocol):
    def __call__(
        self,
        *,
        operation_id: OperationId,
        operation_origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        mailbox_handle_bindings: tuple[StepRuntimeMailboxHandleBinding, ...] = (),
    ) -> RunOwnedOperationPort: ...


class CallFilesystemView(Protocol):
    """The files one execution holds, as a call prepares its targets."""

    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def host_resources(self) -> HostFilesystemResources: ...

    def prepare_target(
        self,
        path: str,
        extent: FilesystemObjectExtent,
        *,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort: ...

    def prepare_creation(self, path: str) -> FilesystemCreationPort: ...


class FilesystemViewLookup(Protocol):
    """Where a call finds the files its execution holds."""

    def lookup(
        self, instance_id: InstanceId, context_id: ContextId, run_id: RunId | None
    ) -> CallFilesystemView: ...


@dataclass(frozen=True)
class LiveStepKernelContext(HostExecutionFileAdmission, PreparedEffectAdmission):
    """One request-scoped context without Agent, session, or persistence authority."""

    context_id: ContextId
    context_lineage: tuple[ContextId, ...]
    workspace_context_id: ContextId | None
    run_id: RunId | None
    step_id: StepId | None
    operation_id: OperationId
    operation_origin: OperationOrigin
    request: SyscallRequest
    workdir: Path | None
    private_root: Path
    filesystem_projection: ContextFilesystemProjection
    filesystem_views: FilesystemViewLookup
    file_policy_resolver: CurrentFilePolicyResolver
    execution_profile_resolver: Callable[[CurrentFilePolicy], ExecutionFilesystemPlan]
    runtime_root: Path
    environment_root: Path
    media_inputs_root: Path
    shared_dir: Path | None
    settings: ExecutionSettings
    input_resource_ids: tuple[ResourceId, ...]
    readonly_resource_roots: tuple[Path, ...]
    effective_sandbox_profile: SandboxProfile
    process_boundary: ResolvedProcessBoundary
    pending_signals: frozenset[AgentSignal]
    runtime_config_resolver: RuntimeConfigResolver
    memory_runtime_resolver: MemoryRuntimeResolver
    run_owned_operations: RunOwnedOperationPort
    context_operations: ContextOperationPort
    live_permissions: LivePermissionResolver
    gateway_sessions: GatewaySessionLifecyclePort
    email_connections: EmailConnectionLifecyclePort
    email_operations: EmailOperationPort
    im_operations: IMOperationPort
    deadline: LocalDeadline
    tool_docs_snapshot: ToolDocsSnapshot | None = None
    network_egress: NetworkEgressPort | None = None
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...] = ()
    package_mcp_server_resolver: PackageMcpServerResolver | None = None
    active_model_metadata: SelectedProviderModelMetadata | None = None
    provider_capability_resolver: ProviderCapabilityResolver | None = None
    provider_session_ownership: ProviderSessionOwnership | None = None
    step_index: int | None = None
    publication_profile_resolver: (
        Callable[[CurrentFilePolicy], SandboxProfile] | None
    ) = None

    @property
    def filesystem_ownership(self) -> tuple[PermissionRequirement, ...]:
        return self.filesystem_views.lookup(
            self.instance_id, self.context_id, self.run_id
        ).ownership

    def prepare_filesystem_target(
        self,
        path: str,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort:
        view = self.filesystem_views.lookup(
            self.instance_id, self.context_id, self.run_id
        )
        return view.prepare_target(
            path, extent, follow_final_symlink=follow_final_symlink
        )

    def prepare_filesystem_creation(self, path: str) -> FilesystemCreationPort:
        view = self.filesystem_views.lookup(
            self.instance_id, self.context_id, self.run_id
        )
        return view.prepare_creation(path)

    def file_service_resources(self) -> HostFilesystemResources:
        return self.filesystem_views.lookup(
            self.instance_id, self.context_id, self.run_id
        ).host_resources

    async def prepare_host_resource_target(
        self,
        path: str,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort:
        view = self.filesystem_views.lookup(
            self.instance_id, self.context_id, self.run_id
        )
        async with self.file_policy_resolver() as policy:
            proposal_veto = self.filesystem_proposal_veto(policy, required_access)
            return view.host_resources.prepare_host_target(
                path,
                extent=extent,
                follow_final_symlink=follow_final_symlink,
                is_write=required_access is FileAccess.READ_WRITE,
                proposal_veto=proposal_veto,
                storage_profile=None
                if self.publication_profile_resolver is None
                else self.publication_profile_resolver(policy),
            )

    def permission_revision(self) -> object:
        """What the permission decision reads, compared for equality."""
        return self.run_owned_operations.permission_revision()

    async def require_execution_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        missing: tuple[PermissionRequirement, ...],
        ownership: tuple[PermissionRequirement, ...],
        refusal_aliases: FilesystemRefusalAliases,
    ) -> None:
        del missing
        await self.require_permissions(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )

    @asynccontextmanager
    async def admit_filesystem_route(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AsyncIterator[VerifiedRoute]:
        while True:
            async with self.file_policy_resolver() as policy:
                result = self.grant_filesystem_held(
                    policy, target, required_access, extent
                )
                if isinstance(result, Success):
                    grant = result.unwrap()
                    try:
                        yield grant.route
                    finally:
                        grant.lease.end()
                    return
                refusal = result.failure()
                request = refusal.approval
                if request is None:
                    raise filesystem_refusal_error(refusal)
            await self.require_permissions(
                request.requirements,
                ownership=request.ownership,
                refusal_aliases=request.refusal_aliases,
            )

    @asynccontextmanager
    async def resume_filesystem_route(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        ownership: tuple[PermissionRequirement, ...] | None = None,
    ) -> AsyncIterator[VerifiedRoute]:
        """Grant a route to an effect whose approval was decided when it was admitted.

        It never asks the operator: a grant that is no longer given refuses.
        """
        async with self.file_policy_resolver() as policy:
            if (policy.context_id, policy.instance_id) != (
                self.context_id,
                self.instance_id,
            ):
                raise PermissionError("File policy belongs to another owner")
            result = grant_filesystem_route(
                policy,
                target,
                required_access=required_access,
                extent=extent,
                ownership=self.filesystem_ownership if ownership is None else ownership,
                revision=self.permission_revision(),
            )
            if not isinstance(result, Success):
                raise filesystem_refusal_error(result.failure())
            grant = result.unwrap()
            try:
                yield grant.route
            finally:
                grant.lease.end()

    @asynccontextmanager
    async def filesystem_target(
        self,
        path: str,
        *,
        required_access: FileAccess = FileAccess.READ_ONLY,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> AsyncIterator[tuple[FilesystemTargetPort, VerifiedRoute]]:
        target = self.prepare_filesystem_target(
            path, extent=extent, follow_final_symlink=follow_final_symlink
        )
        try:
            async with self.admit_filesystem_route(
                target, required_access=required_access, extent=extent
            ) as route:
                yield target, route
        finally:
            target.close()

    def resolve_provider_capability(
        self, provider_name: str
    ) -> ProviderCapability | None:
        resolver = self.provider_capability_resolver
        if resolver is None:
            return None
        return resolver(provider_name)

    async def resolve_runtime_config(
        self, plugin_name: str
    ) -> ToolRuntimeConfigServicePort:
        return await self.runtime_config_resolver(plugin_name)

    async def resolve_package_mcp_servers(self) -> tuple[PackageMcpServer, ...]:
        resolver = self.package_mcp_server_resolver
        if resolver is None:
            return ()
        return await resolver()

    def memory_context_ids(self) -> tuple[ContextId, ...]:
        return self.memory_runtime_resolver.owners

    async def authorize_memory(self, owner: ContextId, access: FileAccess) -> None:
        await self.memory_runtime_resolver.authorize(owner, access)

    def resolve_memory_runtime(self, owner: ContextId) -> MemoryRuntime | None:
        return self.memory_runtime_resolver(owner)

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        return await self.run_owned_operations.submit_outbound_email(intent)

    async def publish_file_shown(self, fact: FileShowDetection, content: bytes) -> None:
        await self.run_owned_operations.publish_file_shown(fact, content)

    async def publish_observation_shown(self, fact: ObservationShownFact) -> None:
        await self.run_owned_operations.publish_observation_shown(fact)

    async def python_value_fingerprint(self, reference: PythonValueRef) -> str:
        return await self.run_owned_operations.python_value_fingerprint(reference)

    def tool_call_operations(self) -> tuple[OperationRecord, ...]:
        invocation_key = self.request.invocation_key
        if invocation_key is None:
            return ()
        return self.run_owned_operations.tool_call_operations(invocation_key)

    @property
    def instance_id(self) -> InstanceId:
        return LOCAL_INSTANCE_ID

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str = "Permission required for this effect",
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
    ) -> GrantedObject:
        return await self.run_owned_operations.require_permissions(
            requirements,
            reason=reason,
            ownership=ownership,
            disclosure=disclosure,
            refusal_aliases=refusal_aliases,
            display=display,
        )

    async def admit_prepared_effect(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        claim: EffectClaim,
    ) -> GrantedObject | None:
        operations = self.run_owned_operations
        if isinstance(operations, PreparedEffectAdmission):
            return await operations.admit_prepared_effect(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
                claim=claim,
            )
        await claim()
        return None


@dataclass(frozen=True)
class LiveStepKernelContextFactory:
    """Bind stable Task capabilities and create a fresh context per request."""

    context_id: ContextId
    context_lineage: tuple[ContextId, ...]
    workspace_context_id: ContextId | None
    run_id: RunId
    workdir: Path | None
    private_root: Path
    filesystem_projection: ContextFilesystemProjection
    filesystem_views: FilesystemViewLookup
    file_policy_resolver: CurrentFilePolicyResolver
    execution_profile_resolver: Callable[[CurrentFilePolicy], ExecutionFilesystemPlan]
    runtime_root: Path
    environment_root: Path
    media_inputs_root: Path
    shared_dir: Path | None
    effective_sandbox_profile: SandboxProfile
    process_boundary: ResolvedProcessBoundary
    settings: ExecutionSettings
    input_resource_ids: tuple[ResourceId, ...]
    readonly_resource_roots: tuple[Path, ...]
    pending_signals: frozenset[AgentSignal]
    runtime_config_resolver: RuntimeConfigResolver
    memory_runtime_resolver: MemoryRuntimeResolver
    run_owned_operation_builder: RunOwnedOperationBuilder
    context_operations: ContextOperationPort
    live_permissions: LivePermissionResolver
    gateway_sessions: GatewaySessionLifecyclePort
    email_connections: EmailConnectionLifecyclePort
    email_operations: EmailOperationPort
    im_operations: IMOperationPort
    tool_docs_snapshot: ToolDocsSnapshot | None = None
    network_egress_factory: (
        Callable[[OperationId, StepId], NetworkEgressPort] | None
    ) = None
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...] = ()
    package_mcp_server_resolver: PackageMcpServerResolver | None = None
    active_model_metadata: SelectedProviderModelMetadata | None = None
    provider_capability_resolver: ProviderCapabilityResolver | None = None
    provider_session_ownership: ProviderSessionOwnership | None = None

    mailbox_bindings: dict[StepId, tuple[StepRuntimeMailboxHandleBinding, ...]] = field(
        default_factory=dict, compare=False
    )

    publication_profile_resolver: (
        Callable[[CurrentFilePolicy], SandboxProfile] | None
    ) = None

    def bind_mailbox_handles(
        self, step_id: StepId, bindings: tuple[StepRuntimeMailboxHandleBinding, ...]
    ) -> None:
        self.mailbox_bindings.clear()
        self.mailbox_bindings[step_id] = bindings

    def __call__(
        self,
        *,
        request: SyscallRequest,
        operation_id: OperationId,
        operation_origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> StepKernelCtx:
        operations = self.run_owned_operation_builder(
            operation_id=operation_id,
            operation_origin=operation_origin,
            step_id=step_id,
            deadline=deadline,
            mailbox_handle_bindings=self.mailbox_bindings.get(step_id, ()),
        )
        return LiveStepKernelContext(
            context_id=self.context_id,
            context_lineage=self.context_lineage,
            workspace_context_id=self.workspace_context_id,
            run_id=self.run_id,
            step_id=step_id,
            operation_id=operation_id,
            operation_origin=operation_origin,
            request=request,
            workdir=self.workdir,
            private_root=self.private_root,
            filesystem_projection=self.filesystem_projection,
            filesystem_views=self.filesystem_views,
            file_policy_resolver=self.file_policy_resolver,
            execution_profile_resolver=self.execution_profile_resolver,
            publication_profile_resolver=self.publication_profile_resolver,
            runtime_root=self.runtime_root,
            environment_root=self.environment_root,
            media_inputs_root=self.media_inputs_root,
            shared_dir=self.shared_dir,
            settings=self.settings,
            active_model_metadata=self.active_model_metadata,
            provider_capability_resolver=self.provider_capability_resolver,
            provider_session_ownership=self.provider_session_ownership,
            tool_docs_snapshot=self.tool_docs_snapshot,
            live_permissions=self.live_permissions,
            input_resource_ids=self.input_resource_ids,
            readonly_resource_roots=self.readonly_resource_roots,
            effective_sandbox_profile=self.effective_sandbox_profile,
            process_boundary=self.process_boundary,
            pending_signals=self.pending_signals,
            runtime_config_resolver=self.runtime_config_resolver,
            package_mcp_server_resolver=self.package_mcp_server_resolver,
            memory_runtime_resolver=self.memory_runtime_resolver,
            context_operations=self.context_operations,
            run_owned_operations=operations,
            gateway_sessions=self.gateway_sessions,
            email_connections=self.email_connections,
            email_operations=self.email_operations,
            im_operations=self.im_operations,
            network_egress=None
            if self.network_egress_factory is None
            else self.network_egress_factory(operation_id, step_id),
            task_session_controlled_routes=self.task_session_controlled_routes,
            deadline=deadline,
            step_index=step_index,
        )


__all__ = [
    "CurrentFilePolicyResolver",
    "LiveStepKernelContext",
    "LiveStepKernelContextFactory",
    "MemoryRuntimeResolver",
    "PackageMcpServerResolver",
    "RunOwnedOperationBuilder",
    "RuntimeConfigResolver",
]
