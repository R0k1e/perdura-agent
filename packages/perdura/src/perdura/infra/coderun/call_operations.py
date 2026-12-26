"""Build the Host operations of one call that a CodeRun makes."""

from collections.abc import Awaitable, Callable

from perdura.abi.execution.handle_work import HandleWork
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.execution.work_operations import WorkCancelRequest
from perdura.abi.json import JsonObject
from perdura.app.prepared_communication_targets import CurrentRequesterApprovalTargets
from perdura.app.work_result_files import AgentSubmissionFiles
from perdura.infra.coderun.host_services import CodeHostServices
from perdura.infra.runtime.context_live_permissions import RunLivePermissionFactory
from perdura.infra.runtime.execution.call_conversations import CallConversations
from perdura.infra.runtime.execution.call_files import CallFiles
from perdura.infra.runtime.execution.recorded_call import CallSources, RecordedCall
from perdura.infra.runtime.execution.run_event_operations import EventServices
from perdura.infra.runtime.execution.run_owned_operations import (
    RunOwnedOperations,
    run_owned_operations,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.syscall.commands import RecordSyscallRequest
from perdura.primitive.identities import ContextId, OperationId


async def code_call_operations(
    runtime: CodeHostServices,
    *,
    context_id: ContextId,
    operation_id: OperationId,
    origin: CodeRunOperationOrigin,
    security: RequestFlags,
    secret_parameters: tuple[str, ...],
    sources: CallSources | None,
    filesystem: ContextFilesystemProjection,
    submission_files: AgentSubmissionFiles,
    user_timezone: str | None,
    cancel_delegated: Callable[[WorkCancelRequest, OperationId], Awaitable[JsonObject]],
    cancel_handle_work: Callable[[OperationId], Awaitable[bool]],
    run_beside: Callable[[RecordSyscallRequest, HandleWork], Awaitable[None]],
) -> RunOwnedOperations:
    authorities = runtime.authorities
    im = await runtime.im_operations(context_id)
    conversations = CallConversations(
        filesystem=filesystem,
        im_admission=await runtime.im_admission(context_id),
        interaction_support=im,
        requester_targets=CurrentRequesterApprovalTargets(
            configurations=runtime.configurations,
            operations=im,
            secret_backend=runtime.secret_backend,
            dashboard_base_url=runtime.bootstrap.public_base_url,
        ),
    )
    call = RecordedCall(
        contexts=runtime.contexts,
        access=authorities.access,
        commands=authorities.commands,
        coordinator=runtime.coordinator,
        configurations=runtime.configurations,
        context_id=context_id,
        operation_id=operation_id,
        operation_origin=origin,
        instance_root=runtime.instance_root,
        clock=runtime.clock,
        deadline_factory=runtime.deadline,
        user_timezone=user_timezone,
        live_permissions=RunLivePermissionFactory(
            runtime.contexts,
            runtime.configurations,
            runtime.coordinator,
            authorities.filesystems,
        ).for_code_run(context_id, security),
        cards=conversations.interactions,
        secret_parameters=secret_parameters,
        sources=sources,
    )
    return run_owned_operations(
        call,
        conversations,
        CallFiles(
            call,
            authorities.resources(context_id),
            submission_files,
            authorities.operations,
        ),
        events=EventServices(
            instance_state=lambda: runtime.catalog.state,
            plugin_agent=runtime.plugin_agent,
            settings=runtime.settings,
            file_sources=authorities.file_sources,
            public_base_url=runtime.bootstrap.public_base_url,
            endpoint_limit=runtime.bootstrap.runtime.webhook_endpoints_per_job,
            deliveries_per_minute=(
                runtime.bootstrap.runtime.webhook_owned_deliveries_per_minute
            ),
        ),
        plugin_agent=runtime.plugin_agent,
        secret_backend=runtime.secret_backend,
        cancel_delegated=cancel_delegated,
        cancel_handle_work=cancel_handle_work,
        run_beside=run_beside,
    )
