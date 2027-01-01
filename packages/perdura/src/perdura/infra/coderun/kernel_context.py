"""Build the kernel context of one call that a CodeRun makes."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Never

from perdura.abi.execution.context_operations import ContextOperationPort
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.network import NetworkEgressPort
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import SyscallRequest
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.provider import ProviderCapability
from perdura.abi.plugin.runtime_settings import (
    PackageMcpServer,
    ToolRuntimeConfigServicePort,
)
from perdura.app.context_memory_access import NativeMemoryCaller
from perdura.app.plugin_host.code_run_tool_surface import code_run_tool_docs
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
    with_values_at_hand,
)
from perdura.infra.coderun.host_services import CodeHostServices
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
)
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimeResolver
from perdura.infra.runtime.execution.provider_session_ownership import (
    RuntimeProviderSessionOwnership,
)
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.run_owned_operations import RunOwnedOperations
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import FilesystemViewLookup
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.kernel.context.code_run_state import CodeRunClaim, code_run_submitter
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.inference_admission import InferenceAdmission
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.context.rows import CODE_RUN_RECORD, INFERENCE, OPERATION
from perdura.kernel.inbox.claims import calling_code, code_of_call
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.runtime_projection import with_run_security
from perdura.primitive.identities import ContextId, OperationId, PluginName, StepId


class _NoMemory:
    """What a call has that reads no memory, or whose Context never ran."""

    owners: tuple[ContextId, ...] = ()

    async def authorize(self, owner: ContextId, access: FileAccess) -> Never:
        raise PermissionError("Memory tools require an originating CodeRun")

    def __call__(self, owner: ContextId) -> None:
        return None


def _calling_code(
    rows: RowReader, operation_id: OperationId
) -> tuple[CodeRunClaim, InferenceAdmission | None] | None:
    """The code a call acts for, and the Inference that submitted it."""

    operation = rows.get(OPERATION, str(operation_id))
    claim = None if operation is None else calling_code(rows, operation)
    if claim is None:
        return None
    record = rows.get(CODE_RUN_RECORD, str(claim.code_run_id))
    if record is None or (record.inference_id is None and record.run_id is None):
        return claim, None
    admission = (
        rows.sound_row(INFERENCE, str(record.inference_id))
        if record.inference_id is not None
        else next(
            iter(rows.sound_where(INFERENCE, "legacy_run", str(record.run_id))), None
        )
    )
    if admission is None:
        raise PermissionError("Memory call has no admitted originating Inference")
    return claim, admission


async def _memory(
    runtime: CodeHostServices,
    request: SyscallRequest,
    call: RecordedCall,
    configuration: ResolvedContext,
    policy: CurrentFilePolicy,
    security: RequestFlags,
) -> MemoryRuntimeResolver:
    if not str(request.name).startswith("memory."):
        return _NoMemory()
    context_id = call.context_id
    calling = await runtime.contexts.read(
        context_id, partial(_calling_code, operation_id=call.operation_id)
    )
    if calling is None:
        return _NoMemory()
    claim, admission = calling
    if admission is not None:
        execution = await runtime.configurations.inference_execution(
            context_id, admission.origin.operation_id
        )
        configuration = execution.configuration
    return await runtime.memory.native_resolver(
        NativeMemoryCaller(
            context_id=context_id,
            configuration=configuration,
            permission_goal_epoch=policy.goal_epoch,
            security=security,
            inference=admission,
            operation_id=call.operation_id,
            claim_id=claim.claim_id,
        )
    )


async def code_run_kernel_context(
    runtime: CodeHostServices,
    *,
    request: SyscallRequest,
    operations: RunOwnedOperations,
    contexts: ContextOperationPort,
    configuration: BuiltContext,
    policy: CurrentFilePolicy,
    security: RequestFlags,
    filesystem: ContextFilesystemProjection,
    files: FilesystemViewLookup,
    network: NetworkEgressPort | None,
    deadline: LocalDeadline,
) -> LiveStepKernelContext:
    """What a driver reads for this call: the Context as it is now."""

    call = operations.call
    context_id = call.context_id
    root = runtime.instance_root
    selected = runtime.configurations.runtime_for(configuration)
    chain = contribution_owner_chain(
        context_lineage=tuple(node.context_id for node in configuration.lineage)
    )

    def boundary_under(sandbox: SandboxMode) -> ResolvedProcessBoundary:
        # A call may wait for a person before it starts its process, which runs
        # in the sandbox in force then.
        return resolve_boundary_for_mode(runtime.process_boundary, sandbox)

    runtime_root = context_runtime_root(root, context_id)
    environment_root = context_environment_root(root, context_id)
    media_inputs_root = context_media_inputs_root(root, context_id)

    @asynccontextmanager
    async def current_policy() -> AsyncIterator[CurrentFilePolicy]:
        async with runtime.configurations.current_lineage(context_id) as lineage:
            leaf = lineage.nodes[-1]
            yield with_run_security(
                CurrentFilePolicy(
                    instance_id=LOCAL_INSTANCE_ID,
                    context_id=leaf.context_id,
                    goal_epoch=leaf.permission_goal_epoch,
                    lineage=lineage,
                    agent_root=filesystem.shared_root,
                    workspace_root=filesystem.workdir,
                    personal_root=filesystem.user_root,
                    home=Path.home(),
                    subscription_id=policy.subscription_id,
                    granted=policy.granted,
                ),
                security,
            )

    def compiled(
        policy: CurrentFilePolicy, *, publication_only: bool = False
    ) -> CompiledRunSandboxProfile:
        boundary = boundary_under(policy.lineage.sandbox)
        # A command joins the private home and temporary directory of its
        # Context, as the code process does.
        private_view = (
            boundary.kind is ProcessBoundaryKind.BWRAP
            and not boundary.isolation_released
        )
        return runtime.profile.compile_for_owner(
            policy=policy,
            configuration=configuration,
            projection=filesystem,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            constructor_private_tmp=private_view and not publication_only,
            runtime_ipc_root=None,
            isolation_released=not publication_only and boundary.isolation_released,
            publication_only=publication_only,
            constructs_process_home=publication_only or private_view,
        )

    # Its code reads values where it cannot wait. The drivers of Perdura read none.
    foreign = selected.driver_registry.is_operation_of_foreign_package(
        str(request.name), chain=chain
    )

    async def runtime_config(plugin_name: str) -> ToolRuntimeConfigServicePort:
        await runtime.configurations.require_context_access(context_id)
        config = project_context_runtime_config(
            PluginName(plugin_name),
            configuration=configuration,
            registry=selected.registry,
            secret_backend=runtime.secret_backend,
            lineage=partial(runtime.configurations.resident_lineage, context_id),
        )
        return await with_values_at_hand(config) if foreign else config

    async def package_mcp_servers() -> tuple[PackageMcpServer, ...]:
        await runtime.configurations.require_context_access(context_id)
        return runtime.capabilities.package_servers_for(configuration)

    def provider_capability(provider_name: str) -> ProviderCapability | None:
        return selected.registry.provider_registry.resolve_capability(
            provider_name, chain=chain
        )

    # A package keys what it keeps by these ids. The drivers of Perdura read
    # none: what they hold belongs to the Context.
    code = (
        await runtime.contexts.read(
            context_id, partial(code_of_call, operation_id=call.operation_id)
        )
        if foreign
        else None
    )
    model_id = configuration.settings.default_model_id
    return LiveStepKernelContext(
        context_id=context_id,
        context_lineage=tuple(node.context_id for node in configuration.lineage),
        workspace_context_id=configuration.workspace_id,
        run_id=None if code is None else code_run_submitter(code),
        step_id=None if code is None else StepId(str(code.code_run_id)),
        operation_id=call.operation_id,
        operation_origin=call.operation_origin,
        request=request,
        workdir=filesystem.workdir,
        private_root=filesystem.shared_root,
        filesystem_projection=filesystem,
        filesystem_views=files,
        file_policy_resolver=current_policy,
        execution_profile_resolver=compiled,
        publication_profile_resolver=lambda policy: (
            compiled(policy, publication_only=True).profile
        ),
        runtime_root=runtime_root,
        environment_root=environment_root,
        media_inputs_root=media_inputs_root,
        shared_dir=filesystem.shared_root,
        settings=configuration.settings,
        process_boundary_resolver=lambda: boundary_under(
            security.sandbox or runtime.configurations.security.sandbox
        ),
        sandbox_profile_resolver=lambda: compiled(policy).profile,
        readonly_resource_roots=tuple(
            dict.fromkeys(
                (
                    *runtime.profile.protected_storage_roots(),
                    filesystem.reference_inputs_root,
                )
            )
        ),
        pending_signals=frozenset(),
        runtime_config_resolver=runtime_config,
        package_mcp_server_resolver=package_mcp_servers,
        memory_runtime_resolver=await _memory(
            runtime, request, call, configuration, policy, security
        ),
        run_owned_operations=operations,
        context_operations=contexts,
        live_permissions=call.live_permissions,
        gateway_sessions=await runtime.scoped_im.effective_sessions(
            context_id=context_id, run_id=None
        ),
        email_connections=runtime.email_connections,
        email_operations=runtime.email,
        im_operations=await runtime.im_operations(context_id),
        deadline=deadline,
        tool_docs_snapshot=code_run_tool_docs(selected.registry, configuration),
        network_egress=network,
        # The endpoints the Host routes for this Context reach its Task
        # sessions as they reach a Run's: only after ordinary authorization.
        task_session_controlled_routes=runtime.session_network_route_resolver(
            context_id=context_id
        ).controlled,
        active_model_metadata=None
        if model_id is None
        else runtime.active_model_metadata(model_id),
        provider_capability_resolver=provider_capability,
        provider_session_ownership=RuntimeProviderSessionOwnership(
            index=selected.resource_authority_index, chain=chain
        ),
    )


__all__ = ["code_run_kernel_context"]
