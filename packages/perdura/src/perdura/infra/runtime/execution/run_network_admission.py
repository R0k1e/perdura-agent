"""Admit egress in its real Step or held Operation through native approval."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationPhase,
)
from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.channel import (
    CommunicationOrigin,
    CommunicationSource,
    OperationCommunicationOrigin,
)
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
from perdura.abi.plugin.permission import (
    LivePermissionResolver,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.prepared_communication_targets import RequesterApprovalTargets
from perdura.infra.runtime.execution.context_network_admission import (
    ContextNetworkAdmission,
)
from perdura.infra.runtime.execution.pre_effect_authorization import (
    authorization_note_target,
    note_authorization,
)
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
    RunIMAdmission,
)
from perdura.infra.runtime.execution.run_interaction_operations import (
    InteractionSupportPort,
    RunInteractionOperations,
)
from perdura.infra.runtime.object_grant import grant_with_approval, unwrap_grant
from perdura.kernel.communication.queries import ChannelHistoryResolution
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import validate_live_operation_permission_origin
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.permissions import GoalApprovalGrants, bind_allow_once_goal
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
)

if TYPE_CHECKING:
    from perdura.infra.runtime.execution.run_owned_operation_executor import (
        RunOperationCommands,
    )


class NetworkContextStates(Protocol):
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...

    def resident_state(self, context_id: ContextId) -> ContextState: ...


async def _resident(
    contexts: NetworkContextStates, context_id: ContextId
) -> ContextState:
    return contexts.resident_state(context_id)


class RunNetworkAdmissionFactory(Protocol):
    def __call__(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
        operation_origin: OperationCommunicationOrigin | None = None,
    ) -> NetworkPermissionAdmission: ...


@dataclass(frozen=True)
class NetworkMessageContext:
    """A real communication source without a fabricated syscall Operation."""

    source: CommunicationSource
    contexts: NetworkContextStates
    commands: RunOperationCommands
    coordinator: ContextAdmissionCoordinator
    clock: Callable[[], OccurredAt]
    deadline_factory: Callable[[], LocalDeadline]
    user_timezone: str | None

    @property
    def context_id(self) -> ContextId:
        return self.source.context_id

    @property
    def run_id(self) -> RunId:
        return self.source.run_id

    @property
    def step_id(self) -> StepId:
        return self.source.step_id

    def snapshot(self) -> ContextState:
        self.coordinator.require_held()
        return self.contexts.resident_state(self.context_id)

    def command_id(self, operation: str) -> CommandId:
        identity = (
            self.source.operation_id
            if isinstance(self.source, OperationCommunicationOrigin)
            else self.source.step_id
        )
        return CommandId(f"network:{self.source.kind}:{identity}:{operation}")

    async def submit(self, command: Command) -> AppendReceipt:
        self.coordinator.require_held()
        return await self.commands.submit_held(
            self.context_id, command, deadline=self.deadline_factory()
        )


@dataclass(frozen=True)
class RunNetworkAdmission:
    goal_grants: GoalApprovalGrants
    requester_targets: RequesterApprovalTargets
    activation: RunActivation
    contexts: NetworkContextStates
    commands: RunOperationCommands
    coordinator: ContextAdmissionCoordinator
    clock: Callable[[], OccurredAt]
    deadline_factory: Callable[[], LocalDeadline]
    filesystem: ContextFilesystemProjection
    interaction_support: InteractionSupportPort
    im_admission: RunIMAdmission
    channel_history: ChannelHistoryResolution
    live_permissions: LivePermissionResolver
    operation_origin: OperationCommunicationOrigin | None = None
    background: ContextNetworkAdmission | None = None
    falls_back: bool = False
    remember_always_allow: (
        Callable[[tuple[AlwaysAllowEntry, ...], str], Awaitable[None]] | None
    ) = None

    def _source(self, current: ContextState) -> CommunicationSource:
        invocation = self.activation.run.invocation
        run = current.run(invocation.run_id)
        if (
            current.record.context_id != invocation.context_id
            or current.record.lifecycle is not ContextLifecycle.OPEN
            or current.record.opened_message_id is None
            or current.record.goal_outcome is not None
            or current.record.permission_goal_epoch != run.permission_goal_epoch
            or current.record.paused
            or run.pause_requested
            or run.cancellation_mode is not None
            or run.cancellation_reason is not None
            or run.error is not None
            or run.attempt != self.activation.attempt
            or (
                current.record.control_action is ContextControlAction.CANCEL
                and current.record.control_execution_id in {None, invocation.run_id}
            )
        ):
            raise ContextCommandRefused("Network source is no longer live")
        if self.operation_origin is not None:
            if (
                self.operation_origin.context_id,
                self.operation_origin.run_id,
            ) != (invocation.context_id, invocation.run_id):
                raise ContextCommandRefused("Network Operation belongs to another Run")
            return self._operation_source(current, run)
        step = current.active_step(invocation.run_id)
        if run.phase in SETTLED_RUN_PHASES or step is None or step.terminal is not None:
            raise ContextCommandRefused("Raw network access has no active source Step")
        return CommunicationOrigin(
            context_id=invocation.context_id,
            run_id=invocation.run_id,
            step_id=step.step_id,
        )

    def _operation_source(
        self, current: ContextState, run: RunRecord
    ) -> CommunicationSource:
        """The pinned operation while it executes, otherwise a real live witness.

        A finished operation is not revived and the executing check stays. The
        same still-active Step, or an executing native handle that names this
        operation as its Host source, is the current resolver input.
        """

        origin = self.operation_origin
        if origin is None:
            raise ContextCommandRefused("Network source is no longer live")
        operation = current.operations.get(origin.operation_id)
        if (
            operation is None
            or (operation.context_id, operation.run_id)
            != (origin.context_id, origin.run_id)
            or current.operations.origin_step_id(operation) != origin.step_id
        ):
            raise ContextCommandRefused("Network source is no longer live")
        if operation.phase is OperationPhase.EXECUTING:
            validate_live_operation_permission_origin(
                origin, current, require_interactive=False
            )
            return origin
        retained = self._retained_live_source(current, run, origin)
        if retained is None:
            raise ContextCommandRefused("Network source is no longer live")
        return retained

    def _retained_live_source(
        self,
        current: ContextState,
        run: RunRecord,
        origin: OperationCommunicationOrigin,
    ) -> CommunicationSource | None:
        if (
            current.record.permission_goal_epoch != origin.goal_epoch
            or run.permission_goal_epoch != origin.goal_epoch
        ):
            return None
        invocation = self.activation.run.invocation
        step = current.active_step(invocation.run_id)
        if (
            step is not None
            and step.terminal is None
            and step.step_id == origin.step_id
            and run.phase not in SETTLED_RUN_PHASES
        ):
            return CommunicationOrigin(
                context_id=invocation.context_id,
                run_id=invocation.run_id,
                step_id=step.step_id,
            )
        for record in current.operations.of_run(invocation.run_id):
            if (
                not isinstance(record, NativeOperationRecord)
                or record.phase is not OperationPhase.EXECUTING
                or record.host_handle_source_operation_id != origin.operation_id
                or (record.context_id, record.run_id)
                != (invocation.context_id, invocation.run_id)
            ):
                continue
            origin_step = current.operations.origin_step_id(record)
            if origin_step is None:
                continue
            child = OperationCommunicationOrigin(
                context_id=record.context_id,
                run_id=invocation.run_id,
                step_id=origin_step,
                operation_id=record.operation_id,
                goal_epoch=current.record.permission_goal_epoch,
            )
            try:
                validate_live_operation_permission_origin(
                    child, current, require_interactive=False
                )
            except ContextCommandRefused:
                continue
            return child
        return None

    def resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkPermissionAdmission:
        """Admit one resource's own activity under its Context, not this call."""

        background = self.background
        if background is None:
            return self
        return background.while_open(resource_is_open)

    def live_or_resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkPermissionAdmission:
        """Admit this call's own traffic while it is live, the resource's after."""

        background = self.background
        if background is None:
            return self
        return replace(
            self, background=background.while_open(resource_is_open), falls_back=True
        )

    def _source_step(self, current: ContextState) -> str | None:
        try:
            return str(self._source(current).step_id)
        except ContextCommandRefused:
            return None

    def _has_live_source(self, current: ContextState) -> bool:
        try:
            self._source(current)
        except ContextCommandRefused:
            return False
        return True

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> GrantedObject:
        context_id = self.activation.run.invocation.context_id
        state = self.contexts.resident_state(context_id)
        # Traffic a Step's process opens is one of that Step's calls, so an
        # Allow once it takes covers the Step's later calls, and the reverse.
        with bind_allow_once_goal(
            self.goal_grants,
            str(context_id),
            state.record.permission_goal_epoch,
            step=self._source_step(state),
        ):
            background = self.background
            if (
                self.falls_back
                and background is not None
                and not self._has_live_source(state)
            ):
                return await background.require_permissions(
                    requirements, reason=reason, ownership=ownership
                )

            async def attempt() -> GrantedObject:
                return await self._require_held(
                    requirements, reason=reason, ownership=ownership
                )

            if self.coordinator.held_by_current_task():
                return await attempt()

            def validate_approval_source(state: ContextState) -> None:
                self._source(state)

            return await grant_with_approval(
                coordinator=self.coordinator,
                contexts=self.contexts,
                context_id=context_id,
                snapshot=lambda: _resident(self.contexts, context_id),
                validate_source=validate_approval_source,
                remember_always=self.remember_always_allow,
                note=self._note_pre_effect_authorization,
                attempt=attempt,
            )

    async def _require_held(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...],
    ) -> GrantedObject:
        self.coordinator.require_held()
        source = self._held_source(requirements)
        try:
            return await self._grant_from(
                source, requirements, reason=reason, ownership=ownership
            )
        except (ContextCommandRefused, PermissionUnavailableError) as refusal:
            # An operation settles without this hold, so the pinned operation
            # read as live here can settle before its card is checked or
            # admitted, as a Shell spawn does while its process opens a
            # connection. The traffic then belongs to the source that outlives
            # the operation. Settling is one-way, so the source is read once
            # more only.
            if (
                isinstance(refusal, PermissionUnavailableError)
                and refusal.reason is not PermissionUnavailableReason.SOURCE_NOT_LIVE
            ):
                raise
            current_source = self._held_source(requirements)
            if current_source == source:
                raise
            return await self._grant_from(
                current_source, requirements, reason=reason, ownership=ownership
            )

    def _held_source(
        self, requirements: tuple[PermissionRequirement, ...]
    ) -> CommunicationSource:
        current = self.contexts.resident_state(
            self.activation.run.invocation.context_id
        )
        try:
            return self._source(current)
        except ContextCommandRefused as error:
            raise PermissionUnavailableError(
                requirements, reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            ) from error

    async def _grant_from(
        self,
        source: CommunicationSource,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...],
    ) -> GrantedObject:
        current = self.contexts.resident_state(source.context_id)
        context = NetworkMessageContext(
            source=source,
            contexts=self.contexts,
            commands=self.commands,
            coordinator=self.coordinator,
            clock=self.clock,
            deadline_factory=self.deadline_factory,
            user_timezone=self.activation.settings.user_timezone,
        )
        communication = RunCommunicationOperations(
            context=context,
            filesystem_projection=self.filesystem,
            registered_files=(),
            channel_history=self.channel_history,
            im_admission=self.im_admission,
            operation_origin=source
            if isinstance(source, OperationCommunicationOrigin)
            else None,
        )
        return unwrap_grant(
            await RunInteractionOperations(
                context=context,
                communication=communication,
                interaction_support=self.interaction_support,
                live_permissions=self.live_permissions,
                requester_targets=self.requester_targets,
            ).grant_permissions(
                requirements,
                reason=reason,
                ownership=ownership,
                revision=current.record.permission_goal_epoch,
            )
        )

    async def _note_pre_effect_authorization(
        self,
        message_ids: tuple[MessageId, ...],
        state: OperationAuthorizationState,
    ) -> None:
        """Note a pre-effect wait on the pinned operation, never a fabricated one.

        A network check that runs after the provider barrier finds EXECUTING
        and leaves that operation unchanged.
        """

        origin = self.operation_origin
        if origin is None or not message_ids:
            return
        self.coordinator.require_held()
        current = self.contexts.resident_state(origin.context_id)
        operation = current.operations.get(origin.operation_id)
        if operation is None:
            return
        target = authorization_note_target(
            operation,
            state=state,
            request_message_ids=message_ids,
            goal_epoch=current.record.permission_goal_epoch,
        )
        if target is None:
            return
        noted_ids, goal_epoch = target
        await note_authorization(
            lambda command: self.commands.submit_held(
                origin.context_id, command, deadline=self.deadline_factory()
            ),
            operation=operation,
            state=state,
            request_message_ids=noted_ids,
            goal_epoch=goal_epoch,
            occurred_at=self.clock(),
        )
