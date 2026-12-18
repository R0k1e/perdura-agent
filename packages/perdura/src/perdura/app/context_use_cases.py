"""Application ingress for authorized native Context navigation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from perdura.abi.context import (
    ContextControlAction,
    ContextTitleSource,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import EndpointKind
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
    DashboardApplicationListView,
    DashboardAttentionView,
    DashboardContextApplicationListView,
    DashboardContextCreateRequest,
    DashboardContextDetailView,
    DashboardContextDirectoryView,
    DashboardContextProgressView,
    DashboardContextResultDetailView,
    DashboardContextResultListView,
    DashboardContextSummaryView,
    DashboardMarkSeenRequest,
    DashboardPersonalContextView,
    DashboardSeenView,
    DashboardWorkspaceResultListView,
)
from perdura.contracts.dashboard.deliveries import DashboardDeliveryPage
from perdura.contracts.dashboard.receipts import (
    DashboardItemReceipt,
    DashboardReceiptPeriod,
    DashboardWorkspaceDirectoryView,
    DashboardWorkspaceReceipts,
)
from perdura.contracts.dashboard.result_page import DashboardResultPage
from perdura.contracts.dashboard.runs import (
    DashboardRunDetailView,
    DashboardRunListView,
)
from perdura.contracts.dashboard.work_items import (
    DashboardContextWorkItemDetailView,
    DashboardPersonalDelegationView,
)
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.goal_status import context_goal_status
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resource_access import parent_context_control_grant
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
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
    RunId,
    RuntimeComponentId,
    WorkItemId,
)
from returns.result import Failure, Result, Success

WORKSPACE_AGENT_ROLE = "Workspace agent"
"""The responsible role every workspace records for itself."""


def workspace_responsible(
    personal: ContextEndpointDescriptor,
    context_id: ContextId,
    *,
    model_id: str | None = None,
) -> ContextEndpointDescriptor:
    """A workspace's own responsible endpoint: Personal's Agent name, its own role."""

    return ContextEndpointDescriptor(
        kind=EndpointKind.CONTEXT,
        context_id=context_id,
        display_name=personal.display_name,
        role=WORKSPACE_AGENT_ROLE,
        driver=LlmDriverSpec(model_id=model_id, description=""),
    )


class ContextResultRuntime(ContextSettingsRuntime, Protocol):
    def new_deadline(self) -> LocalDeadline: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


class ContextApplicationService(Protocol):
    async def scheduling(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[ContextSchedulingView, BoundaryError]: ...
    async def control(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        *,
        action: ContextControlAction,
        expected_revision: int,
    ) -> Result[ContextSchedulingView, BoundaryError]: ...
    @property
    def rename(self) -> RenameApplicationService: ...

    async def create(
        self, call: MutationCallContext, request: DashboardContextCreateRequest
    ) -> Result[DashboardContextDetailView, BoundaryError]: ...

    async def patch_metadata(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextMetadataPatch,
    ) -> Result[ContextMetadataResult, BoundaryError]: ...

    async def mark_seen(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: DashboardMarkSeenRequest,
    ) -> Result[DashboardSeenView, BoundaryError]: ...

    async def personal_delegations(
        self, call: BoundaryCallContext, request_ids: frozenset[MessageId]
    ) -> Result[tuple[DashboardPersonalDelegationView, ...], BoundaryError]: ...

    async def cancel_personal_delegation(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request_id: MessageId,
        work_id: WorkItemId,
    ) -> Result[None, BoundaryError]: ...

    async def work_item(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
    ) -> Result[DashboardContextWorkItemDetailView, BoundaryError]: ...
    async def attention(
        self, call: BoundaryCallContext
    ) -> Result[DashboardAttentionView, BoundaryError]: ...
    async def deliveries(
        self,
        call: BoundaryCallContext,
        *,
        since: float | None,
        until: float | None,
        limit: int,
        cursor: str | None,
    ) -> Result[DashboardDeliveryPage, BoundaryError]: ...
    async def result_page(
        self,
        call: BoundaryCallContext,
        *,
        query: str | None,
        context_id: ContextId | None,
        include_archived: bool,
        limit: int,
        cursor: str | None,
    ) -> Result[DashboardResultPage, BoundaryError]: ...
    async def workspace_applications(
        self, call: BoundaryCallContext
    ) -> Result[DashboardApplicationListView, BoundaryError]: ...
    async def progress(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextProgressView, BoundaryError]: ...
    async def work_item_accounting(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[WorkItemAccounting, BoundaryError]: ...

    async def receipts_period(
        self,
        call: BoundaryCallContext,
        *,
        since: float,
        until: float,
        day_starts: tuple[float, ...] = (),
    ) -> Result[DashboardReceiptPeriod, BoundaryError]: ...

    async def workspace_receipts(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        since: float | None = None,
        until: float | None = None,
        include_open: bool = False,
    ) -> Result[DashboardWorkspaceReceipts, BoundaryError]: ...
    async def item_receipt(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        item_id: WorkItemId,
    ) -> Result[DashboardItemReceipt, BoundaryError]: ...

    async def summary(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextSummaryView, BoundaryError]: ...
    async def directory(
        self, call: BoundaryCallContext
    ) -> Result[DashboardContextDirectoryView, BoundaryError]: ...
    async def workspaces(
        self, call: BoundaryCallContext, *, include_home: bool = False
    ) -> Result[DashboardWorkspaceDirectoryView, BoundaryError]: ...
    async def personal(
        self, call: BoundaryCallContext
    ) -> Result[DashboardPersonalContextView, BoundaryError]: ...
    async def detail(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextDetailView, BoundaryError]: ...
    async def applications(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId | None = None,
    ) -> Result[DashboardContextApplicationListView, BoundaryError]: ...
    async def runs(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardRunListView, BoundaryError]: ...
    async def run(
        self, call: BoundaryCallContext, context_id: ContextId, run_id: RunId
    ) -> Result[DashboardRunDetailView, BoundaryError]: ...
    async def results(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextResultListView, BoundaryError]: ...
    async def workspace_results(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardWorkspaceResultListView, BoundaryError]: ...
    async def result(
        self, call: BoundaryCallContext, context_id: ContextId, result_id: MessageId
    ) -> Result[DashboardContextResultDetailView, BoundaryError]: ...


async def _read[T](
    call: BoundaryCallContext, operation: Callable[[BoundaryCallContext], Awaitable[T]]
) -> Result[T, BoundaryError]:
    principal = call.principal_id
    if principal is None:
        return Failure(
            UnauthenticatedBoundaryError(
                problem=BoundaryProblem(message="Authentication is required.")
            )
        )
    return await boundary_result(lambda: operation(call))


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
        self._queries = queries
        self._runtime = runtime
        self._provisioning = provisioning
        self._folders = folders
        self._conversations = conversations
        self._rename = RenameUseCases(runtime, reopen_reclaimed=reopen_reclaimed)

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
                    goal_status=context_goal_status(state),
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
                    goal_status=context_goal_status(state),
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
                    # An unnamed Context stores no title: it shows its clipped
                    # goal until its first Run's naming inference records one.
                    if request.name is None:
                        initial_title = None
                        title_source = ContextTitleSource.UNKNOWN
                    else:
                        initial_title = request.name
                        title_source = ContextTitleSource.MANUAL
                    intent = ContextProvisioningIntent(
                        context_id=context_id,
                        parent_context_id=parent_id,
                        layer=AgentRole.WORKSPACE,
                        operation_id=OperationId(identity),
                        source_request_digest=request_digest,
                        title=initial_title,
                        title_source=title_source,
                        goal=request.goal,
                        initial_responsible=workspace_responsible(
                            responsible, context_id
                        ),
                        initial_declarations=ContextDeclarations(
                            resource_grants=(parent_context_control_grant(parent_id),)
                        ),
                        parent_endpoint=responsible,
                        workspace_folder=folder,
                    )
                await self._provisioning.create_held(intent)
            return Success(await self._queries.detail(call.call, context_id))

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
            goal=request.goal,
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

    async def work_item(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
    ) -> Result[DashboardContextWorkItemDetailView, BoundaryError]:
        return await _read(
            call,
            lambda native: self._queries.work_item(native, context_id, work_item_id),
        )

    async def personal_delegations(
        self, call: BoundaryCallContext, request_ids: frozenset[MessageId]
    ) -> Result[tuple[DashboardPersonalDelegationView, ...], BoundaryError]:
        return await _read(
            call, lambda native: self._queries.personal_delegations(native, request_ids)
        )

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

    async def attention(
        self, call: BoundaryCallContext
    ) -> Result[DashboardAttentionView, BoundaryError]:
        return await _read(call, self._queries.attention)

    async def deliveries(
        self,
        call: BoundaryCallContext,
        *,
        since: float | None,
        until: float | None,
        limit: int,
        cursor: str | None,
    ) -> Result[DashboardDeliveryPage, BoundaryError]:
        return await _read(
            call,
            lambda native: self._queries.deliveries(
                native, since=since, until=until, limit=limit, cursor=cursor
            ),
        )

    async def result_page(
        self,
        call: BoundaryCallContext,
        *,
        query: str | None,
        context_id: ContextId | None,
        include_archived: bool,
        limit: int,
        cursor: str | None,
    ) -> Result[DashboardResultPage, BoundaryError]:
        return await _read(
            call,
            lambda native: self._queries.result_page(
                native,
                query=query,
                context_id=context_id,
                include_archived=include_archived,
                limit=limit,
                cursor=cursor,
            ),
        )

    async def workspace_applications(
        self, call: BoundaryCallContext
    ) -> Result[DashboardApplicationListView, BoundaryError]:
        return await _read(call, self._queries.workspace_applications)

    async def progress(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextProgressView, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.progress(native, context_id)
        )

    async def work_item_accounting(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[WorkItemAccounting, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.work_item_accounting(native, context_id)
        )

    async def receipts_period(
        self,
        call: BoundaryCallContext,
        *,
        since: float,
        until: float,
        day_starts: tuple[float, ...] = (),
    ) -> Result[DashboardReceiptPeriod, BoundaryError]:
        return await _read(
            call,
            lambda native: self._queries.receipts_period(
                native, since=since, until=until, day_starts=day_starts
            ),
        )

    async def workspace_receipts(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        since: float | None = None,
        until: float | None = None,
        include_open: bool = False,
    ) -> Result[DashboardWorkspaceReceipts, BoundaryError]:
        return await _read(
            call,
            lambda native: self._queries.workspace_receipts(
                native, context_id, since=since, until=until, include_open=include_open
            ),
        )

    async def item_receipt(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        item_id: WorkItemId,
    ) -> Result[DashboardItemReceipt, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.item_receipt(native, context_id, item_id)
        )

    async def summary(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextSummaryView, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.summary(native, context_id)
        )

    async def directory(
        self, call: BoundaryCallContext
    ) -> Result[DashboardContextDirectoryView, BoundaryError]:
        return await _read(call, self._queries.directory)

    async def workspaces(
        self, call: BoundaryCallContext, *, include_home: bool = False
    ) -> Result[DashboardWorkspaceDirectoryView, BoundaryError]:
        return await _read(
            call,
            lambda native: self._queries.workspaces(native, include_home=include_home),
        )

    async def personal(
        self, call: BoundaryCallContext
    ) -> Result[DashboardPersonalContextView, BoundaryError]:
        return await _read(call, self._queries.personal)

    async def detail(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextDetailView, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.detail(native, context_id)
        )

    async def applications(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId | None = None,
    ) -> Result[DashboardContextApplicationListView, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.applications(native, context_id, run_id)
        )

    async def runs(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardRunListView, BoundaryError]:
        return await _read(call, lambda native: self._queries.runs(native, context_id))

    async def run(
        self, call: BoundaryCallContext, context_id: ContextId, run_id: RunId
    ) -> Result[DashboardRunDetailView, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.run(native, context_id, run_id)
        )

    async def results(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextResultListView, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.results(native, context_id)
        )

    async def workspace_results(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardWorkspaceResultListView, BoundaryError]:
        return await _read(
            call, lambda native: self._queries.workspace_results(native, context_id)
        )

    async def result(
        self, call: BoundaryCallContext, context_id: ContextId, result_id: MessageId
    ) -> Result[DashboardContextResultDetailView, BoundaryError]:
        return await _read(
            call,
            lambda native: self._queries.result(native, context_id, result_id),
        )
