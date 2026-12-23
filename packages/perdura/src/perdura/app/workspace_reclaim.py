"""Perdura closes a Context whose Agent finished and that nothing still uses.

No Agent closes itself. On the CodeRun runtime a workspace persists until the
person archives it, and Perdura closes an idle child Agent; on the Step runtime
it closes a settled workspace. The residency reconcile loop asks this rule
about every open Context of that layer at each log advance and at Host start,
and one that qualifies closes through the one archive cascade. Nothing is
deleted and no timer is involved. A reclaim is told apart from a person's
archive by its close Command identity, so a message can reopen it.
"""

from collections.abc import Callable
from typing import Protocol

from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.tool.availability import AgentRole
from perdura.app.channel_use_cases import reader_endpoints
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_close_completion import ContextCloseCommandPort
from perdura.app.reclaimed_workspace_reopening import (
    WORKSPACE_RECLAIM_COMPONENT,
    reclaim_close_command_id,
)
from perdura.app.stored_message_views import (
    agent_endpoints,
    read_through,
    readers_channels,
)
from perdura.kernel.communication.attention_queries import (
    DELIVERY_ENTRY_BOUND,
    delivered_messages_for_reader,
    pending_owned_interaction,
    stored_delivered_messages,
)
from perdura.kernel.communication.models import MessageContentKind
from perdura.kernel.communication.stored_messages import StoredMessage
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.execution_input import (
    WakeReadinessEvidence,
    holds_input_to_judge,
    pending_context_event_origins,
    pending_context_wake_deliveries,
    prove_read_readiness,
)
from perdura.kernel.context.inference_reading import historical_runs
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.run_attention import (
    inference_needing_attention,
    latest_inference,
    run_needing_attention,
)
from perdura.kernel.context.scheduling.models import SchedulePhase
from perdura.kernel.context.state import (
    ContextHistoryNotLoaded,
    ContextState,
    CurrentContextState,
)
from perdura.kernel.delivery.attention import unread_failed_sends
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.inbox.retained import consumed_retained_inputs
from perdura.kernel.inbox.wakes import context_input_wakes
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import NativeOperationState
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    OccurredAt,
    OperationId,
    PluginName,
)

_SETTLED_EXECUTIONS = frozenset(
    {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.WAITING}
)


class ReclaimSnapshots(Protocol):
    async def current(self, context_id: ContextId) -> ContextState: ...
    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def read_result_read_evidence(
        self,
        context_id: ContextId,
        through: LogPosition,
        operation_ids: frozenset[OperationId],
    ) -> NativeOperationState: ...

    async def read_child_readiness_operations(
        self,
        context_id: ContextId,
        through: LogPosition,
        operation_ids: frozenset[OperationId],
    ) -> NativeOperationState: ...


class OwnedApplications(Protocol):
    async def owned_held(self, state: ContextState) -> tuple[PluginName, ...]:
        """The apps the Context itself owns, read under the admission hold."""
        ...


_SETTLED_DELIVERIES = frozenset({DeliveryPhase.SUCCEEDED, DeliveryPhase.ABANDONED})


def _reclaimable(state: ContextState) -> bool:
    # A failed execution is kept for the person to see and retry; only an
    # Agent's own return settles a workspace Perdura may reclaim.
    runs = historical_runs(state)
    latest = runs[-1] if runs else None
    native = latest_inference(state)
    if native is not None and (
        latest is None
        or latest.admitted_at is None
        or native.admitted_at >= latest.admitted_at
    ):
        return (
            native.lifecycle is not None
            and native.lifecycle.phase is InferencePhase.SUCCEEDED
        )
    return latest is not None and latest.phase is RunPhase.SUCCEEDED


def _quiet(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
    readiness: WakeReadinessEvidence | None = None,
) -> bool:
    """Nothing in this Context runs, waits on the person or can wake it."""

    # A parked execution counts as settled here: what could wake it, other
    # than a new message, is each checked below.
    if (
        state.record.paused
        or state.code_runs.active_inference() is not None
        or state.code_runs.pending
        or any(run.phase not in _SETTLED_EXECUTIONS for run in historical_runs(state))
    ):
        return False
    # The end of a task it delegated still has to reach it.
    if any(delegation.outcome is None for delegation in state.delegations):
        return False
    # The runtime's own instruction watches live only while an execution does;
    # what the Agent subscribed is what keeps a workspace going.
    if any(
        record.status
        in {EventSubscriptionStatus.ACTIVE, EventSubscriptionStatus.PAUSED}
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
        for record in state.events.subscriptions
    ):
        return False
    if any(
        schedule.phase is SchedulePhase.PENDING
        for schedule in state.schedules.schedules
    ):
        return False
    # Every unsettled Operation is current state.
    if any(
        operation.phase is not OperationPhase.SETTLED
        for operation in state.current_operations.operations
    ):
        return False
    # A message still being delivered needs its connection open.
    if any(
        delivery.phase not in _SETTLED_DELIVERIES
        for delivery in state.delivery.deliveries
    ):
        return False
    # Open work, waiting or not, is unfinished.
    if state.work.open_items(state.record.context_id):
        return False
    # Input that will admit an execution, such as an answer committed while the
    # goal was settling, is still to be worked on.
    triggered = {
        run.invocation.wake_message_id for run in legacy_runs.retained_runs(state)
    } | {
        run.invocation.communication_origin.message_id
        for run in legacy_runs.retained_runs(state)
        if run.invocation.communication_origin is not None
    }
    triggered.update(
        item.origin.input_message_id for item in state.code_runs.admissions
    )
    triggered.update(
        item.communication_origin.message_id
        for item in state.code_runs.admissions
        if item.communication_origin is not None
    )
    consumed = consumed_retained_inputs(state)
    if (
        pending_context_event_origins(state, definitions)
        or any(
            item.message_id not in triggered
            for item in pending_context_wake_deliveries(
                state, definitions, readiness=readiness
            )
        )
        or any(
            item.assigned_run_id is None
            and item.message_id not in triggered | consumed
            and context_input_wakes(state, item.message_id, definitions)
            for item in state.conversation_inputs
        )
    ):
        return False

    # Any request still shown to the person keeps the workspace, an approval
    # its goal outgrew included: answering it needs the workspace open.
    if (
        pending_owned_interaction(state.communication, state.record.context_id, None)
        is not None
    ):
        return False
    # A message an Agent sent the person that they have not seen yet is still
    # waiting on them, an alert included, and so is a failed send no execution
    # has read.
    return not _unread_delivery(state) and not unread_failed_sends(state)


_DELIVERED_KINDS = frozenset((MessageContentKind.TEXT, MessageContentKind.MEDIA))


def _unread_delivery(state: ContextState) -> bool:
    """Whether the Agent sent the person a Message they have not seen yet.

    A current view holds every Message after a reader's cursor, so the
    deliveries it holds answer as the complete state does.
    """

    readers = reader_endpoints(state)
    communication = state.communication
    if communication.is_complete:
        return bool(
            delivered_messages_for_reader(
                communication, readers, owner=state.record.context_id
            ).unread
        )
    channels = readers_channels(state, readers)
    agents = agent_endpoints(state)
    sent = tuple(
        StoredMessage(communication.message_order(message.message_id), message)
        for message in reversed(communication.messages)
        if message.channel_id in channels
        and message.sender_endpoint_id in agents
        and message.content.kind in _DELIVERED_KINDS
    )
    return bool(
        stored_delivered_messages(
            sent[: DELIVERY_ENTRY_BOUND + 1],
            readers,
            read_through=read_through(state, readers),
        ).unread
    )


def _binds_inbound(gateways: InstanceGatewayState, members: frozenset[str]) -> bool:
    """A Context-owned IM connection or mailbox keeps a workspace listening."""

    return (
        any(
            profile.owner.scope is OwnerScopeKind.CONTEXT
            and profile.owner.owner_id in members
            and not profile.retired
            for profile in gateways.profiles
        )
        or any(
            binding.owner_context_id in members for binding in gateways.email_bindings
        )
        or any(
            str(connection.execution.context_id) in members
            for connection in gateways.email_connections
        )
    )


def _needs_history(
    state: ContextState, definitions: EffectiveMessageDefinitionRegistry
) -> bool:
    """Whether judging the pending input reads history current state lacks."""

    try:
        _quiet(state, definitions)
    except ContextHistoryNotLoaded:
        return True
    return False


class OwedForwarding(Protocol):
    async def forward_held(self, context_id: ContextId) -> None: ...


class WorkspaceReclaim:
    def __init__(
        self,
        *,
        contexts: ReclaimSnapshots,
        forwarding: OwedForwarding,
        definitions: Callable[[ContextId], EffectiveMessageDefinitionRegistry],
        directory: Callable[[], ContextDirectory],
        gateways: Callable[[], InstanceGatewayState],
        applications: OwnedApplications,
        commands: ContextCloseCommandPort,
        coordinator: ContextAdmissionCoordinator,
        deadline: Callable[[], LocalDeadline],
        clock: Callable[[], OccurredAt],
        layer: AgentRole,
    ) -> None:
        # On the CodeRun runtime a workspace persists and Perdura closes its
        # idle child Agents; on the Step runtime it closes settled workspaces.
        self._layer = layer
        self._contexts = contexts
        self._forwarding = forwarding
        self._definitions = definitions
        self._directory = directory
        self._gateways = gateways
        self._applications = applications
        self._commands = commands
        self._coordinator = coordinator
        self._deadline = deadline
        self._clock = clock

    async def _awaited_by_parent(self, state: ContextState) -> bool:
        """Whether its parent delegated work it has not yet received the end of."""

        parent_id = state.record.parent_context_id
        if parent_id is None:
            return False
        try:
            parent = await self._contexts.current(parent_id)
        except ContextRuntimeUnavailableError:
            return True
        return any(
            delegation.receiver_context_id == state.record.context_id
            and delegation.outcome is None
            for delegation in parent.delegations
        )

    async def _forwarded(self, members: list[ContextState]) -> bool:
        """Hand over what each member still owes other Contexts.

        A member closed while it owes Messages never hands them over, so each
        forwards first and is judged on the state that leaves. One that could
        not forward stays for a later pass.
        """

        for member in members:
            member_id = member.record.context_id
            try:
                await self._forwarding.forward_held(member_id)
            except Exception as error:
                logger.warning(
                    "Reclaim waits for {}: its owed Messages were not handed"
                    " over ({}: {})",
                    member_id,
                    type(error).__name__,
                    error,
                )
                return False
        return True

    async def __call__(self, context_id: ContextId) -> bool:
        """Close a settled, unused Context; return whether a close was requested."""

        entry = self._directory().entry(context_id)
        if entry is None or entry.intent.layer is not self._layer:
            return False
        async with self._coordinator.hold():
            workspace = await self._contexts.current(context_id)
            record = workspace.record
            if record.lifecycle is not ContextLifecycle.OPEN:
                return False
            # An empty-instructions container holds a worker run from outside; it is
            # settled once every Agent in it is.
            container = (
                not record.instructions
                and not legacy_runs.retained_runs(workspace)
                and not workspace.code_runs.admissions
            )
            if not container and not _reclaimable(workspace):
                return False
            if await self._awaited_by_parent(workspace):
                return False
            directory = self._directory()
            members = [workspace]
            try:
                for descendant_id in directory.descendant_context_ids(context_id):
                    descendant = directory.entry(descendant_id)
                    if (
                        descendant is None
                        or descendant.phase is not ContextProvisioningPhase.READY
                    ):
                        return False
                    members.append(await self._contexts.current(descendant_id))
            except ContextRuntimeUnavailableError:
                return False
            if not await self._forwarded(members):
                return False
            try:
                members = [
                    await self._contexts.current(member.record.context_id)
                    for member in members
                ]
            except ContextRuntimeUnavailableError:
                return False

            # Whether pending input still wakes a member reads the history of
            # the results it names; bounded readiness evidence answers that
            # from the stored records, and only a notice it cannot bound
            # loads the history.
            evidence: dict[ContextId, WakeReadinessEvidence | None] = {}
            try:
                judged = []
                for member in members:
                    member_id = member.record.context_id
                    if holds_input_to_judge(member):
                        proof = (
                            await prove_read_readiness(
                                member,
                                self._contexts.read_result_read_evidence,
                                self._contexts.read_child_readiness_operations,
                            )
                            if isinstance(member, CurrentContextState)
                            else None
                        )
                        evidence[member_id] = proof
                        if proof is None and _needs_history(
                            member, self._definitions(member_id)
                        ):
                            member = await self._contexts.snapshot(member_id)
                    judged.append(member)
                members = judged
            except ContextRuntimeUnavailableError:
                return False
            if not all(
                _quiet(
                    member,
                    self._definitions(member.record.context_id),
                    evidence.get(member.record.context_id),
                )
                for member in members
            ):
                return False
            # On the Step runtime a child Agent works from its creation; one
            # whose first execution has not been admitted yet is still to run.
            if self._layer is AgentRole.WORKSPACE and not all(
                member.runs or member.code_runs.admissions for member in members[1:]
            ):
                return False
            # Failed work stays for the person to see and retry, a descendant
            # that failed for a system reason included.
            if any(
                run_needing_attention(member) is not None
                or inference_needing_attention(member) is not None
                for member in members
            ):
                return False
            if container and (
                len(members) == 1
                or not all(_reclaimable(member) for member in members[1:])
            ):
                return False
            if _binds_inbound(
                self._gateways(),
                frozenset(str(member.record.context_id) for member in members),
            ):
                return False
            for member in members:
                if member.record.lifecycle is not ContextLifecycle.OPEN:
                    continue
                if await self._applications.owned_held(member):
                    return False
            command_id = reclaim_close_command_id(context_id, record.revision)
            logger.info(
                "WorkspaceReclaim: closing a settled workspace; "
                "its drivers release their sessions; context_id={} revision={}",
                context_id,
                record.revision,
            )
            await self._commands.submit_held(
                context_id,
                Command(
                    command_id=command_id,
                    name=REQUEST_CONTEXT_CLOSE,
                    data=RequestContextClose(
                        context_id=context_id,
                        expected_revision=record.revision,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=WORKSPACE_RECLAIM_COMPONENT,
                        ),
                    ),
                ),
                deadline=self._deadline(),
            )
            return True
