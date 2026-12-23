"""Bind filesystem applications to the Host's canonical Context owners."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from perdura.abi.notice.message_name import MessageName
from perdura.app.application_boundary import BoundaryCallContext, MutationCallContext
from perdura.app.context_actor_access import (
    ContextChangeSubscription,
    ContextLogAdvanceSubscription,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.read_cursor_commands import AdvanceChannelReadCursor
from perdura.kernel.communication.stored_messages import StoredMessageReads
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.lifecycle_commands import ReopenContext, RequestContextClose
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.projections import StepProjectionFacts
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
)


class LocalContextFileRuntime:
    def __init__(
        self,
        *,
        instance: PluginCatalogRuntime,
        contexts: ContextSupervisor,
        reads: LocalOperatorContextReads,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        commands: ContextCommandAdmission,
        resources: Callable[[ContextId], ResourceApplicationService],
        deadline: Callable[[], LocalDeadline],
    ) -> None:
        self._instance = instance
        self._contexts = contexts
        self._reads = reads
        self._configurations = configurations
        self._coordinator = coordinator
        self._commands = commands
        self._resources = resources
        self._deadline = deadline

    @property
    def state(self) -> InstanceState:
        return self._instance.state

    async def request_close_reconciliation(self, context_id: ContextId) -> None:
        await self._contexts.request_close_reconciliation(context_id)

    def new_deadline(self) -> LocalDeadline:
        return self._deadline()

    def command_time(self) -> OccurredAt:
        return self._instance.command_time()

    def hold(self) -> AbstractAsyncContextManager[None]:
        return self._coordinator.hold()

    async def snapshot(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self._reads.snapshot(call_context, context_id)

    async def current(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self._reads.current(call_context, context_id)

    async def read_replay_step(
        self, call_context: BoundaryCallContext, context_id: ContextId, step_id: StepId
    ) -> StepProjectionFacts:
        return await self._reads.read_replay_step(call_context, context_id, step_id)

    async def require_context_access_held(self, context_id: ContextId) -> None:
        await self._configurations.require_context_access_held(context_id)

    async def submit(
        self,
        call_context: MutationCallContext,
        context_id: ContextId,
        command: Command,
    ) -> AppendReceipt:
        await self._reads.snapshot(call_context.call, context_id)
        receipt = await self._contexts.read_command_receipt(
            context_id, command.command_id
        )
        # The lifecycle use case has already admitted operator close under the
        # hold, including an archive joining a reclaim. Reopen carries its own
        # lineage and read cursors can still advance in an archived workspace.
        if receipt is None and not (
            isinstance(command.data, ReopenContext | AdvanceChannelReadCursor)
            or (
                isinstance(command.data, RequestContextClose)
                and command.data.is_operator_request
            )
        ):
            await self.require_context_access_held(context_id)
        return await self._commands.submit_held(
            context_id, command, deadline=self._deadline()
        )

    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        await self._reads.snapshot(call_context, context_id)
        return await self._contexts.read_command_receipt(context_id, command_id)

    async def configuration_for(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        return await self._configurations.configuration_for(state, run_id)

    async def read_configuration(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        return await self._configurations.read_configuration(state, run_id)

    async def read_configuration_held(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        return await self._configurations.read_configuration_held(state, run_id)

    def subscribe_activity(self) -> ContextLogAdvanceSubscription:
        return self._contexts.subscribe_activity()

    def subscribe_changes(self) -> ContextChangeSubscription:
        return self._contexts.subscribe_changes()

    def invalidate_backend(self) -> None:
        self._contexts.invalidate_backend()

    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory:
        return await self._reads.directory(call_context)

    def definitions(self, context_id: ContextId) -> EffectiveMessageDefinitionRegistry:
        return self._contexts.artifacts_for(context_id).message_definitions

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self._contexts.subscribe(context_id)

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        return await self._contexts.read_after(context_id, position, limit=limit)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self._contexts.get_message(context_id, message_id)

    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[PostedCommunicationMessage, ...]:
        return await self._reads.pending_requests(call, state)

    async def stored_messages(
        self, call: BoundaryCallContext, state: ContextState
    ) -> StoredMessageReads:
        return await self._reads.stored_messages(call, state)

    async def read_by_name(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        await self._reads.snapshot(call, context_id)
        return await self._contexts.read_by_name(
            context_id, name, after=after, limit=limit
        )

    async def configuration_for_held(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        return await self._configurations.configuration_for_held(state, run_id)

    async def lineage_for_held(self, state: ContextState) -> ContextLineage:
        return await self._configurations.lineage_for_held(state)

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | InferenceAddress | None = None
    ) -> ContextFilesystemRoots:
        return self._contexts.directories.roots(context_id)

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        return self._resources(context_id)

    def instance_resource_service(self) -> ResourceApplicationService:
        return self._instance.instance_resource_service()

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await self._instance.submit_instance(command)
