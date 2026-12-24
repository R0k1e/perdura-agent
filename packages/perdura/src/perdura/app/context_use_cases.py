"""Application ingress for authorized native Context navigation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Concatenate, Protocol

from perdura.abi.context import (
    ContextControlAction,
)
from perdura.abi.execution.context_operations import ContextCreateOptions
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    IdempotencyConflictBoundaryError,
    MutationCallContext,
    UnauthenticatedBoundaryError,
    authorize_operator_call,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_creation import (
    ContextCreationOrigin,
    context_creation_intent,
)
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_settings_use_cases import ContextSettingsRuntime
from perdura.app.reclaimed_workspace_reopening import OperatorWorkspaceSenders
from perdura.app.rename_use_case import RenameApplicationService, RenameUseCases
from perdura.app.work_item_accounting import WorkItemAccounting
from perdura.app.workspace_folder import WorkspaceFolderPolicy
from perdura.contracts.context_control import ContextSchedulingView
from perdura.contracts.context_metadata import (
    ContextMetadataPatch,
    ContextMetadataResult,
)
from perdura.contracts.dashboard.contexts import (
    DashboardContextCreateRequest,
    DashboardContextDetailView,
    DashboardMarkSeenRequest,
    DashboardSeenView,
)
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.instance.dashboard_seen import (
    RECORD_DASHBOARD_SEEN,
    DashboardSeenRecord,
    RecordDashboardSeen,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    RuntimeComponentId,
    WorkItemId,
)
from returns.result import Failure, Result, Success


class ContextResultRuntime(ContextSettingsRuntime, Protocol):
    def new_deadline(self) -> LocalDeadline: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


class ContextUseCases:
    def __init__(
        self,
        queries: ContextDashboardQueries,
        *,
        runtime: ContextResultRuntime,
        provisioning: ContextProvisioningService,
        folders: WorkspaceFolderPolicy,
        reopen_reclaimed: OperatorWorkspaceSenders | None = None,
        conversations: ContextConversationDispatcher | None = None,
    ) -> None:
        self.queries = queries
        self._runtime = runtime
        self._provisioning = provisioning
        self._folders = folders
        self._conversations = conversations
        self._rename = RenameUseCases(runtime, reopen_reclaimed=reopen_reclaimed)

    async def read[**P, T](
        self,
        call: BoundaryCallContext,
        query: Callable[Concatenate[BoundaryCallContext, P], Awaitable[T]],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> Result[T, BoundaryError]:
        """Run one of `queries` for an authenticated caller at the boundary."""

        if call.principal_id is None:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(message="Authentication is required.")
                )
            )
        return await boundary_result(lambda: query(call, *args, **kwargs))

    async def work_item_accounting(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[WorkItemAccounting, BoundaryError]:
        return await self.read(call, self.queries.work_item_accounting, context_id)

    async def scheduling(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[ContextSchedulingView, BoundaryError]:
        async def read() -> ContextSchedulingView:
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                return ContextSchedulingView(
                    context_id=context_id,
                    control_revision=state.record.control_revision,
                    status=context_execution_status(state),
                )

        return await boundary_result(read)

    async def control(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        *,
        action: ContextControlAction,
        expected_revision: int,
    ) -> Result[ContextSchedulingView, BoundaryError]:
        async def write() -> ContextSchedulingView:
            async with self._runtime.hold():
                await self._runtime.snapshot(call.call, context_id)
                await self._runtime.require_context_access_held(context_id)
                command_id = derive_ingress_command_id(
                    call.idempotency_key, CONTROL_CONTEXT
                )
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CONTROL_CONTEXT,
                        data=ControlContext(
                            context_id=context_id,
                            expected_revision=expected_revision,
                            action=action,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId(
                                    "context.control.operator"
                                ),
                            ),
                        ),
                    ),
                )
                state = await self._runtime.snapshot(call.call, context_id)
                return ContextSchedulingView(
                    context_id=context_id,
                    control_revision=state.record.control_revision,
                    status=context_execution_status(state),
                )

        return await boundary_result(write)

    @property
    def rename(self) -> RenameApplicationService:
        """The one rename use case, shared by both planes and the title patch."""

        return self._rename

    async def create(
        self, call: MutationCallContext, request: DashboardContextCreateRequest
    ) -> Result[DashboardContextDetailView, BoundaryError]:
        if call.call.principal_id is None:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(message="Authentication is required.")
                )
            )

        async def write() -> Result[DashboardContextDetailView, BoundaryError]:
            identity = derive_intent_digest(
                "dashboard.context.create",
                str(call.call.principal_id),
                str(call.idempotency_key),
            )
            request_digest = derive_intent_digest(
                "dashboard.context.create.request", request.model_dump_json()
            )
            async with self._runtime.hold():
                directory = await self._runtime.snapshot_directory(call.call)
                context_id = directory.mint_context_id(
                    identity, (None, None, OperationId(identity))
                )
                retained = next(
                    (
                        entry.intent
                        for entry in directory.entries
                        if entry.intent.context_id == context_id
                    ),
                    None,
                )
                if retained is not None:
                    if retained.source_request_digest != request_digest:
                        return Failure(
                            IdempotencyConflictBoundaryError(
                                problem=BoundaryProblem(
                                    message="Idempotency-Key was reused with different input."
                                )
                            )
                        )
                    intent = retained
                else:
                    admitted = self._folders.admit_requested(request.folder)
                    if isinstance(admitted, Failure):
                        return Failure(admitted.failure())
                    folder = admitted.unwrap()
                    parent_id = directory.personal_context_id
                    if parent_id is None:
                        raise LookupError("Personal Context has not been provisioned")
                    parent = await self._runtime.snapshot(call.call, parent_id)
                    endpoint_id = parent.record.responsible_endpoint_id
                    if endpoint_id is None:
                        raise ValueError("Personal Context has no responsible endpoint")
                    responsible = parent.communication.endpoint(
                        endpoint_id
                    ).endpoint.descriptor
                    if not isinstance(responsible, ContextEndpointDescriptor):
                        raise ValueError(
                            "Personal Context responsibility has another endpoint kind"
                        )
                    # An untitled Context shows its clipped instructions.
                    intent = context_creation_intent(
                        ContextCreateOptions(
                            instructions=request.instructions, folder=folder
                        ),
                        role=AgentRole.WORKSPACE,
                        context_id=context_id,
                        parent=responsible,
                        origin=ContextCreationOrigin(
                            operation_id=OperationId(identity),
                            source_request_digest=request_digest,
                        ),
                        title=request.name,
                    )
                await self._provisioning.create_held(intent)
            return Success(await self.queries.detail(call.call, context_id))

        return await boundary_result_passthrough(write)

    async def patch_metadata(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextMetadataPatch,
    ) -> Result[ContextMetadataResult, BoundaryError]:
        if call.call.principal_id is None:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(message="Authentication is required.")
                )
            )

        return await self._rename.retitle_context(
            call,
            context_id,
            expected_revision=request.expected_revision,
            title=request.title,
            instructions=request.instructions,
        )

    async def mark_seen(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: DashboardMarkSeenRequest,
    ) -> Result[DashboardSeenView, BoundaryError]:
        async def write() -> DashboardSeenView:
            authorize_operator_call(call.call)
            async with self._runtime.hold():
                await self._runtime.snapshot(call.call, context_id)
                seen = self._runtime.state.dashboard_seen
                if seen.is_unseen(
                    request.kind, context_id, request.subject, request.version
                ):
                    command_id = derive_ingress_command_id(
                        call.idempotency_key, RECORD_DASHBOARD_SEEN
                    )
                    await self._runtime.submit_instance(
                        Command(
                            command_id=command_id,
                            name=RECORD_DASHBOARD_SEEN,
                            data=RecordDashboardSeen(
                                record=DashboardSeenRecord(
                                    kind=request.kind,
                                    context_id=context_id,
                                    subject=request.subject,
                                    version=request.version,
                                ),
                                message_id=derive_message_id(command_id, 0),
                                occurred_at=self._runtime.command_time(),
                            ),
                        )
                    )
                recorded = self._runtime.state.dashboard_seen.seen_version(
                    request.kind, context_id, request.subject
                )
                if recorded is None:
                    raise RuntimeError("The viewed record was not committed")
                return DashboardSeenView(
                    kind=request.kind, subject=request.subject, seen_version=recorded
                )

        return await boundary_result(write)

    async def cancel_personal_delegation(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request_id: MessageId,
        work_id: WorkItemId,
    ) -> Result[None, BoundaryError]:
        async def write() -> None:
            authorize_operator_call(call.call)
            if self._conversations is None:
                raise LookupError("Personal delegation is absent")
            await self._conversations.cancel_workspace_delegation(
                context_id,
                request_id,
                work_id,
                idempotency_key=call.idempotency_key,
                occurred_at=self._runtime.command_time(),
            )

        return await boundary_result(write)
