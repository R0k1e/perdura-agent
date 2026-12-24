"""Admit directed canonical input through the same Context command writer."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.context_operations import (
    ContextDelegateRequest,
    ContextHostOperation,
    ContextSendRequest,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOrigin,
    OperationPhase,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
    require_context_control_access,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_delegation import (
    Attach,
    ContextDelegationActorPort,
    ContextDelegations,
    idle_work_reminder,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.reclaimed_workspace_reopening import (
    ReclaimedWorkspaceSender,
    deliver_to_workspace,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import ChannelProjection, CommunicationState
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.code_run_definitions import continued_inference
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    InferencePhase,
)
from perdura.kernel.context.commands import (
    AdmitConversationInference,
    AdmitInference,
    AssignConversationInput,
    ContextCommandRefused,
)
from perdura.kernel.context.conversation import (
    ContextConversationInput,
    InferenceInvocation,
    RunCommunicationOrigin,
)
from perdura.kernel.context.conversation_projection import (
    conversation_candidate_runs,
    conversation_origin_can_be_admitted,
    is_completed_blocking_approval_reply,
)
from perdura.kernel.context.definitions import (
    ADMIT_CONVERSATION_INFERENCE,
    ADMIT_INFERENCE,
    ASSIGN_CONVERSATION_INPUT,
)
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.execution_input import (
    WakeReadinessEvidence,
    holds_input_to_judge,
    pending_context_event_origins,
    pending_context_wake_deliveries,
    prove_read_readiness,
)
from perdura.kernel.context.held_messages import RECENT_MESSAGES_PER_CHANNEL
from perdura.kernel.context.inference_reading import controlled_inference
from perdura.kernel.context.operation_source import calling_code
from perdura.kernel.context.received_message import (
    RECEIVE_CONTEXT_MESSAGE,
    ContextMessageReceived,
    ReceiveContextMessage,
)
from perdura.kernel.context.request_flags import posted_flags, posting_request
from perdura.kernel.context.routing import DeliveryBasis, DeliveryRouting
from perdura.kernel.context.state import (
    ContextHistoryNotLoaded,
    ContextState,
    CurrentContextState,
)
from perdura.kernel.context.work.commands import CANCEL_WORK
from perdura.kernel.context.work.models import CancelWorkItem
from perdura.kernel.context.work.records import (
    WorkCancellationReason,
    WorkItemRecord,
)
from perdura.kernel.inbox.entries import inbox_entry, require_inbox_entry
from perdura.kernel.inbox.inputs import conversation_input
from perdura.kernel.inbox.retained import (
    retained_deliveries_of_message,
    retained_run_consumed,
)
from perdura.kernel.inbox.wakes import context_input_wakes
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import run_position
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import MessageLogPage
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.run.final_failure import awaits_system_recovery, steps_ended
from perdura.kernel.run.inbox_models import RunInboxFrame
from perdura.kernel.run.maintenance_round import (
    idle_maintenance_inference_id,
    idle_maintenance_run_id,
    is_idle_maintenance,
)
from perdura.kernel.run.models import MUTATING_RUN_PHASES
from perdura.kernel.run.runtime_projection import (
    code_call_security,
    flags_for_a_child,
    instance_flags,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    WorkItemId,
)


def _controlled_phase(state: ContextState) -> str | None:
    admission = controlled_inference(state)
    if admission is not None and admission.lifecycle is not None:
        return admission.lifecycle.phase.value
    identity = state.record.control_execution_id
    if identity is None:
        return None
    position = run_position(state, identity)
    return None if position is None else legacy_runs.run_at(state, position).phase.value


def _needs_history(
    state: ContextState, definitions: EffectiveMessageDefinitionRegistry
) -> bool:
    """Whether judging the pending input reads history current state lacks."""

    try:
        pending_context_wake_deliveries(state, definitions)
        pending_context_event_origins(state, definitions)
    except ContextHistoryNotLoaded:
        return True
    return False


def _goes_on(state: ContextState, item: ContextConversationInput) -> bool:
    """Whether a pending event hands on the work of an inference that ran full."""

    return continued_inference(state, item.message_id) is not None


def _message_may_be_admitted(
    state: ContextState,
    item: ContextConversationInput,
    resume_wake: MessageId | None,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Whether a pending message from someone else may start or join an inference.

    It must still wake the model and must not belong to an execution it
    joins instead, such as a retained Run it answers.
    """

    if item.channel_id is None or not item.unowned:
        return False
    posted = state.communication.posted_message(item.source_message_id)
    return (
        posted.sender_endpoint_id != context_endpoint_id(state.record.context_id)
        and not is_completed_blocking_approval_reply(state, posted)
        and not conversation_candidate_runs(state, posted)
        and conversation_origin_can_be_admitted(
            state,
            RunCommunicationOrigin(
                channel_id=item.channel_id,
                source_context_id=item.source_context_id,
                message_id=item.source_message_id,
            ),
            resume_wake,
        )
        and context_input_wakes(state, item.message_id, definitions)
    )


def _claimed_beside(
    state: ContextState,
    lead: ContextConversationInput,
    resume_wake: MessageId | None,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[MessageId, ...]:
    """Every other pending input the inference a message leads claims with it.

    That is each other message that may be admitted, whatever it replies to,
    and each waking event, so none of them wakes an inference of its own
    afterwards. Work that goes on after an inference ran full keeps its own
    inference, as does work waiting for its Maintenance.
    """

    waiting = _waits_for_maintenance(state)
    events = {
        item.message_id
        for item in pending_context_event_origins(state, definitions)
        if item.message_id not in waiting and not _goes_on(state, item)
    }
    return tuple(
        item.message_id
        for item in state.conversation_inputs
        if item.message_id != lead.message_id
        and inbox_entry(state, item.message_id) is not None
        and not retained_run_consumed(state, item.message_id)
        and (
            item.message_id in events
            if item.channel_id is None
            else _message_may_be_admitted(state, item, resume_wake, definitions)
        )
    )


def _waits_for_maintenance(state: ContextState) -> frozenset[MessageId]:
    """The unfinished work of full inferences whose Maintenance has not ended.

    Maintenance answers the request each of them made or, failing, drops it;
    the work goes on either way.
    """

    requested = {request.request_id for request in state.context_sections.head.requests}
    return frozenset(
        item.message_id
        for item in state.conversation_inputs
        if item.unowned
        and (full := continued_inference(state, item.message_id)) is not None
        and full.maintenance_request_id in requested
    )


def _send_command_id(
    sender_id: ContextId, receiver_id: ContextId, operation_id: OperationId
) -> CommandId:
    return CommandId(
        derive_intent_digest(
            "context.send", str(sender_id), str(receiver_id), str(operation_id)
        )
    )


def sent_message_id(
    sender_id: ContextId, receiver_id: ContextId, operation_id: OperationId
) -> MessageId:
    """The message one ``send`` operation posts into its receiver."""

    return derive_message_id(_send_command_id(sender_id, receiver_id, operation_id), 0)


class ContextWakeActorPort(ContextDelegationActorPort, Protocol):
    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...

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


@dataclass(frozen=True)
class PersonalRequestDelegation:
    """One delegation made under a Personal request, as Personal can show it."""

    request_id: MessageId
    record: DelegationRecord
    # None while the Workspace cannot be read.
    item: WorkItemRecord | None
    unavailable: ContextRuntimeUnavailableError | None


def _handed_through(
    communication: CommunicationState,
    channel_id: ChannelId,
    last_received: MessageId | None,
) -> int | None:
    """The order through which a receiver was handed a Channel's Messages.

    `last_received` is the newest Message of the Channel the receiver holds,
    -1 when it holds none. None when this value cannot tell that every
    Message after it is held: a current view that does not hold it, or holds
    a full window of the Channel's newest Messages after it.
    """

    through = -1
    if last_received is not None:
        if communication.holds_message(last_received):
            through = communication.message_order(last_received)
        elif not communication.is_complete:
            return None
    if communication.is_complete:
        return through
    held_after = communication.held_channel_messages_after(channel_id, through)
    return None if len(held_after) >= RECENT_MESSAGES_PER_CHANNEL else through


class ContextConversationDispatcher:
    def __init__(
        self,
        *,
        contexts: ContextWakeActorPort,
        definitions: Callable[[ContextId], EffectiveMessageDefinitionRegistry],
        commands: ContextCommandAdmission,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        deadline: Callable[[], LocalDeadline],
        execution_config: ExecutionConfig,
        resources: Callable[[ContextId], ResourceApplicationService],
        reopening: ReclaimedWorkspaceSender,
    ) -> None:
        self._reopening = reopening
        self._contexts = contexts
        # Contexts whose execution settles the CodeRuns a stop or start ended.
        self._held: set[ContextId] = set()
        self._definitions = definitions
        self._commands = commands
        self._configurations = configurations
        self._coordinator = coordinator
        self._deadline = deadline
        self._execution = execution_config
        self._resources = resources
        self._delegations = ContextDelegations(
            contexts=contexts,
            commands=commands,
            configurations=configurations,
            deadline=deadline,
            resources=resources,
        )

    def hold_admission(self, context_id: ContextId) -> None:
        """Admit nothing for this Context until `release_admission`.

        Held while its execution settles the CodeRuns a stop ends or a start
        finds left running, one commit each; admitting after the first would
        start one inference per settlement.
        """

        self._held.add(context_id)

    def release_admission(self, context_id: ContextId) -> None:
        """Admit again; the holder dispatches what was held back."""

        self._held.discard(context_id)

    async def forward_held(self, context_id: ContextId) -> None:
        """Hand the other Contexts every Message of this one they are owed.

        A Context closed while it still owes Messages would never hand them
        over, so whatever closes a settled Context forwards first.
        """

        self._coordinator.require_held()
        await self._forward_context_messages(await self._contexts.current(context_id))

    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None:
        async with self._coordinator.hold():
            state = await self._contexts.current(context_id)
            await self._forward_context_messages(state)
            await self._delegations.reconcile_held(state)
            await self._delegations.route_inputs_held(state)
            await self._delegations.claim_for_subscriptions_held(state)
            if context_id in self._held:
                # Messages still move; only admission waits for the
                # interrupted CodeRuns to settle.
                return
            state = await self._contexts.current(context_id)
            if (
                state.record.lifecycle is not ContextLifecycle.OPEN
                or state.record.paused
                or (
                    state.record.creation_requires_activation
                    and state.record.creation_message_id is None
                )
            ):
                return
            try:
                await self._configurations.require_context_access_held(context_id)
            except ContextAccessDenied:
                return
            if state.code_runs.active_inference() is not None:
                return
            deferred: tuple[ContextConversationInput, ...] = ()
            if not any(
                run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
                and state.code_runs.admission_for_legacy_run(run.invocation.run_id)
                is None
                for run in legacy_runs.retained_runs(state)
            ):
                readiness: WakeReadinessEvidence | None = None
                if isinstance(state, CurrentContextState) and holds_input_to_judge(
                    state
                ):
                    readiness = await prove_read_readiness(
                        state,
                        self._contexts.read_result_read_evidence,
                        self._contexts.read_child_readiness_operations,
                    )
                    if readiness is None and _needs_history(
                        state, self._definitions(context_id)
                    ):
                        state = await self._contexts.snapshot(context_id)
                elif (
                    not isinstance(state, CurrentContextState)
                    and not state.holds_whole_history
                    and _needs_history(state, self._definitions(context_id))
                ):
                    # The owner holds its history with only some Messages.
                    state = await self._contexts.snapshot(context_id)
                conversations = {
                    item.message_id
                    for item in state.conversation_inputs
                    if item.channel_id is not None
                }
                triggered = {
                    run.invocation.wake_message_id
                    for run in legacy_runs.retained_runs(state)
                }
                triggered.update(
                    admission.request_message_id
                    for admission in state.code_runs.admissions
                )
                waiting = _waits_for_maintenance(state)
                eligible = {
                    item.message_id: item
                    for item in pending_context_wake_deliveries(
                        state,
                        self._definitions(context_id),
                        readiness=readiness,
                    )
                    if not retained_run_consumed(state, item.message_id)
                    and item.message_id not in conversations | triggered | waiting
                }
                wake = min(
                    eligible.values(), key=lambda item: int(item.position), default=None
                )
                opening = (
                    (state.record.creation_message_id or state.record.opened_message_id)
                    if not legacy_runs.retained_runs(state)
                    and not state.code_runs.admissions
                    and (
                        state.record.creation_message_id is not None
                        or (
                            state.record.layer is not AgentRole.PERSONAL
                            and bool(state.record.instructions.strip())
                        )
                    )
                    else None
                )
                resume = (
                    state.record.control_message_id
                    if state.record.control_action is ContextControlAction.RESUME
                    and state.record.control_message_id not in triggered
                    and (
                        state.record.control_execution_id is not None
                        or state.record.control_inference_id is not None
                    )
                    and _controlled_phase(state) == InferencePhase.PAUSED.value
                    else None
                )
                retry = (
                    state.record.control_message_id
                    if state.record.control_action is ContextControlAction.RETRY
                    and state.record.control_message_id not in triggered
                    and (
                        state.record.control_execution_id is not None
                        or state.record.control_inference_id is not None
                    )
                    and _controlled_phase(state) == InferencePhase.FAILED.value
                    else None
                )
                pending_conversation = any(
                    item.channel_id is not None
                    and state.communication.posted_message(
                        item.source_message_id
                    ).sender_endpoint_id
                    != context_endpoint_id(context_id)
                    and item.unowned
                    and conversation_origin_can_be_admitted(
                        state,
                        RunCommunicationOrigin(
                            channel_id=item.channel_id,
                            source_context_id=item.source_context_id,
                            message_id=item.source_message_id,
                        ),
                        resume,
                    )
                    for item in state.conversation_inputs
                )
                if (
                    resume is not None
                    and state.record.control_occurred_at is not None
                    and not pending_conversation
                ):
                    await self._admit_wake(
                        state, resume, state.record.control_occurred_at
                    )
                elif (
                    retry is not None
                    and state.record.control_occurred_at is not None
                    and not pending_conversation
                ):
                    await self._admit_wake(
                        state, retry, state.record.control_occurred_at
                    )
                elif (
                    legacy_runs.retained_runs(state)
                    and not state.code_runs.admissions
                    and awaits_system_recovery(legacy_runs.retained_runs(state)[-1])
                ):
                    # First of all inputs: the replacement answers what its Run
                    # was started for, and reads what arrived since beside it.
                    failed = legacy_runs.retained_runs(state)[-1]
                    if (
                        failed.transition_message_id is None
                        or failed.transitioned_at is None
                    ):
                        raise ValueError(
                            "Recovery requires committed execution failure evidence"
                        )
                    await self._admit_wake(
                        state,
                        failed.transition_message_id,
                        failed.transitioned_at,
                        recovery_of=failed.invocation.run_id,
                    )
                elif wake is not None:
                    await self._admit_wake(
                        state,
                        wake.message_id,
                        require_inbox_entry(state, wake.message_id).at,
                    )
                elif events := tuple(
                    item
                    for item in pending_context_event_origins(
                        state, self._definitions(context_id)
                    )
                    if item.message_id not in waiting
                ):
                    # One inference reads every waking input pending now, such
                    # as the settlements of all the code a Host stop ended. A
                    # pending message leads it: its inference claims them, and
                    # they wake one only if it does not come. Work to go on,
                    # such as that of an inference that ran full, keeps its own
                    # inference first.
                    if pending_conversation and not any(
                        _goes_on(state, item) for item in events
                    ):
                        deferred = events
                    else:
                        await self._admit_events(state, events)
                elif opening is not None and not (
                    pending_conversation and state.record.layer is AgentRole.WORKSPACE
                ):
                    await self._admit_wake(
                        state, opening, self._directory_occurrence(state)
                    )
                elif (
                    not pending_conversation
                    and not waiting
                    and (reminder := idle_work_reminder(state)) is not None
                ):
                    await self._commands.submit_held(
                        context_id, reminder, deadline=self._deadline()
                    )
                state = await self._contexts.current(context_id)
            if state.code_runs.active_inference() is not None:
                return
            for pending in state.conversation_inputs:
                if pending.channel_id is None or not pending.unowned:
                    continue
                if state.communication.posted_message(
                    pending.source_message_id
                ).sender_endpoint_id == context_endpoint_id(context_id):
                    continue
                current = await self._contexts.current(context_id)
                actual = next(
                    item
                    for item in current.conversation_inputs
                    if item.message_id == pending.message_id
                )
                if actual.channel_id is None or not actual.unowned:
                    continue
                previous_runs = tuple(
                    str(delivery.run_id)
                    for delivery in retained_deliveries_of_message(
                        current, actual.message_id
                    )
                )
                posted = current.communication.posted_message(actual.source_message_id)
                if is_completed_blocking_approval_reply(current, posted):
                    continue
                candidates = conversation_candidate_runs(current, posted)
                # A Context admits one execution at a time: an input that does
                # not join the admitted one, such as a Maintenance, follows it.
                if len(candidates) > 1 or (
                    not candidates
                    and any(
                        run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
                        for run in legacy_runs.retained_runs(current)
                    )
                ):
                    continue
                origin = RunCommunicationOrigin(
                    channel_id=actual.channel_id,
                    source_context_id=actual.source_context_id,
                    message_id=actual.source_message_id,
                )
                resume_wake = (
                    current.record.control_message_id
                    if current.record.control_action is ContextControlAction.RESUME
                    and not any(
                        run.invocation.wake_message_id
                        == current.record.control_message_id
                        for run in legacy_runs.retained_runs(current)
                    )
                    and not any(
                        item.request_message_id == current.record.control_message_id
                        for item in current.code_runs.admissions
                    )
                    else None
                )
                if not candidates and not conversation_origin_can_be_admitted(
                    current, origin, resume_wake
                ):
                    continue
                source = RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context-conversation"),
                )
                if candidates:
                    command_id = derive_downstream_command_id(
                        actual.message_id, ASSIGN_CONVERSATION_INPUT
                    )
                    if previous_runs:
                        command_id = CommandId(
                            derive_intent_digest(
                                "conversation-assignment",
                                str(actual.message_id),
                                *previous_runs,
                            )
                        )
                    command = Command(
                        command_id=command_id,
                        name=ASSIGN_CONVERSATION_INPUT,
                        data=AssignConversationInput(
                            context_id=context_id,
                            run_id=candidates[0].invocation.run_id,
                            origin=origin,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=posted.occurred_at,
                            source=source,
                        ),
                    )
                else:
                    if not context_input_wakes(
                        current, actual.message_id, self._definitions(context_id)
                    ):
                        continue
                    endpoint_id = current.record.responsible_endpoint_id
                    if endpoint_id is None:
                        raise ContextCommandRefused(
                            "Conversation Context has no responsible endpoint"
                        )
                    responsible = current.communication.endpoint(
                        endpoint_id
                    ).endpoint.descriptor
                    if (
                        not isinstance(responsible, ContextEndpointDescriptor)
                        or responsible.context_id != context_id
                    ):
                        raise ContextCommandRefused(
                            "Conversation responsibility is not Context-owned"
                        )
                    configuration = (
                        await self._configurations.configuration_for_admission_held(
                            current, input_message_id=origin.message_id
                        )
                    )
                    identity = sha256(
                        json.dumps(
                            (
                                "context-conversation",
                                context_id,
                                actual.channel_id,
                                actual.message_id,
                                previous_runs,
                            ),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest()
                    invocation = InferenceInvocation(
                        context_id=context_id,
                        operation_id=OperationId(f"conversation-{identity}"),
                        communication_origin=origin,
                        wake_message_id=resume_wake,
                    )
                    command_id = derive_downstream_command_id(
                        actual.message_id, ADMIT_CONVERSATION_INFERENCE
                    )
                    if previous_runs:
                        command_id = CommandId(
                            derive_intent_digest(
                                "conversation-admission",
                                str(actual.message_id),
                                *previous_runs,
                            )
                        )
                    # The message's inference also reads every other input
                    # pending now, so none of them wakes another inference.
                    claimed = _claimed_beside(
                        current, actual, resume_wake, self._definitions(context_id)
                    )
                    command = Command(
                        command_id=command_id,
                        name=ADMIT_CONVERSATION_INFERENCE,
                        data=AdmitConversationInference(
                            invocation=invocation,
                            configuration=configuration,
                            responsible=responsible,
                            claimed_input_ids=claimed,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=posted.occurred_at,
                            source=source,
                        ),
                    )
                await self._commands.submit_held(
                    context_id, command, deadline=self._deadline()
                )
                if command.name == ADMIT_CONVERSATION_INFERENCE:
                    return
            if deferred:
                state = await self._contexts.current(context_id)
                if state.code_runs.active_inference() is None and (
                    events := tuple(
                        item
                        for item in pending_context_event_origins(
                            state, self._definitions(context_id)
                        )
                        if item.message_id not in _waits_for_maintenance(state)
                    )
                ):
                    await self._admit_events(state, events)

    async def send_from_code_operation(
        self,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
        request: ContextSendRequest,
        attach: Attach | None = None,
    ) -> MessageId:
        """Post one message from this Agent into an Agent directly below it."""

        receiver_id = request.context_id

        async def admit() -> tuple[ContextState, ContextId]:
            state = await self.require_code_operation_held(
                context_id, origin, operation_id, ContextHostOperation.SEND
            )
            if (
                ContextSendRequest.model_validate(
                    state.current_operations.require(operation_id).request.arguments
                )
                != request
            ):
                raise ContextAccessDenied("send requires its current CodeRun operation")
            target = await self._contexts.current(receiver_id)
            if target.record.parent_context_id != context_id:
                raise ContextAccessDenied(
                    "send reaches only the Agents directly below you"
                )
            require_context_control_access(
                await self._configurations.lineage_for_held(target),
                context_id,
                FileAccess.READ_WRITE,
            )
            return state, receiver_id

        async def deliver(
            state: ContextState, _restored: ContextState | None
        ) -> MessageId:
            await self._configurations.require_context_access_held(receiver_id)
            receiver = await self._contexts.current(receiver_id)
            channel_id = parent_context_channel_id(receiver_id, context_id)
            sender = context_endpoint_id(context_id)
            if not receiver.communication.is_member(channel_id, sender):
                raise ContextAccessDenied(
                    "send reaches only the Agents directly below you"
                )
            if receiver.record.lifecycle is not ContextLifecycle.OPEN:
                raise ContextAccessDenied(
                    "That Agent is closed: reopen() it before sending to it"
                )
            policy = await self._configurations.runtime_file_policy(state)
            channel = PermissionRequirement(
                object=ChannelPermissionObject(
                    instance_id=policy.instance_id,
                    context_id=receiver_id,
                    channel_id=channel_id,
                ),
                level=PermissionLevel.READ_WRITE,
            )
            decision = policy.resolve((channel,), ownership=(channel,))
            if not decision.permits_effect:
                raise PermissionDeniedError(
                    tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                    refusal=decision.refusal,
                )
            command_id = _send_command_id(context_id, receiver_id, operation_id)
            message_id = derive_message_id(command_id, 0)
            if receiver.communication.stores_message(message_id):
                return message_id
            occurred_at = state.current_operations.require(operation_id).requested_at
            await self._commands.submit_held(
                receiver_id,
                Command(
                    command_id=command_id,
                    name=POST_MESSAGE,
                    data=PostCommunicationMessage(
                        channel_id=channel_id,
                        sender_endpoint_id=sender,
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT, text=request.message
                        ),
                        attachments=()
                        if attach is None
                        else await attach(command_id, occurred_at),
                        message_id=message_id,
                        occurred_at=occurred_at,
                        reply_to=None,
                        origin=None,
                        request_flags=flags_for_a_child(
                            code_call_security(
                                state, state.current_operations.require(operation_id)
                            ),
                            instance=instance_flags(policy),
                        )
                        if receiver.record.layer is AgentRole.CHILD
                        else None,
                    ),
                ),
                deadline=self._deadline(),
            )
            return message_id

        return await deliver_to_workspace(
            self._coordinator.hold, self._reopening, admit, deliver
        )

    async def delegate_from_code_operation(
        self,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
        request: ContextDelegateRequest,
        attach: Attach | None = None,
    ) -> WorkItemRecord:
        """Delegate the task one CodeRun operation asked for."""

        async def admit() -> tuple[tuple[ContextState, CodeRunClaim], ContextId | None]:
            state = await self.require_code_operation_held(
                context_id, origin, operation_id, ContextHostOperation.DELEGATE
            )
            operation = state.current_operations.require(operation_id)
            if ContextDelegateRequest.model_validate(operation.request.arguments) != (
                request
            ) or not isinstance(origin, CodeRunOperationOrigin):
                raise ContextAccessDenied(
                    "delegate requires its current CodeRun operation"
                )
            claim = calling_code(state, operation)
            if claim is None:
                raise ContextAccessDenied("delegate requires a current CodeRun claim")
            try:
                target = await self._contexts.current(request.context_id)
            except ContextNotFoundError:
                # The delivery below refuses it with its own reason.
                return (state, claim), None
            below = target.record.parent_context_id == context_id
            if below:
                require_context_control_access(
                    await self._configurations.lineage_for_held(target),
                    context_id,
                    FileAccess.READ_WRITE,
                )
            return (state, claim), request.context_id if below else None

        async def deliver(
            admitted: tuple[ContextState, CodeRunClaim], _restored: ContextState | None
        ) -> WorkItemRecord:
            state, claim = admitted
            return await self._delegate_held(
                state,
                claim,
                operation_id,
                request,
                state.current_operations.require(operation_id).requested_at,
                attach,
            )

        return await deliver_to_workspace(
            self._coordinator.hold, self._reopening, admit, deliver
        )

    async def _delegate_held(
        self,
        state: ContextState,
        claim: CodeRunClaim,
        operation_id: OperationId,
        request: ContextDelegateRequest,
        occurred_at: OccurredAt,
        attach: Attach | None,
    ) -> WorkItemRecord:
        return await self._delegations.delegate_held(
            state,
            request,
            intent=str(operation_id),
            anchor_message_id=await self._delegation_anchor(state, claim, request),
            occurred_at=occurred_at,
            attach=attach,
            code_run_id=claim.code_run_id,
            request_flags=flags_for_a_child(
                code_call_security(
                    state, state.current_operations.require(operation_id)
                ),
                instance=instance_flags(
                    await self._configurations.runtime_file_policy(state)
                ),
            ),
        )

    async def _delegation_anchor(
        self,
        state: ContextState,
        claim: CodeRunClaim,
        request: ContextDelegateRequest,
    ) -> MessageId | None:
        """The person's request a Personal delegation answers, if there is one.

        A delegation made for one of the delegator's own WorkItems hangs under
        that WorkItem, not under a message. Otherwise it answers the message
        that woke the inference, or the message a subscription claimed.
        """

        if request.parent is not None or state.record.layer is not AgentRole.PERSONAL:
            return None
        submission = state.code_runs.submission(claim.code_run_id)
        if submission is None:
            return None
        if submission.inference_origin is not None:
            candidate = submission.inference_origin.input_message_id
            received = conversation_input(state, candidate)
            candidate = candidate if received is None else received.source_message_id
        else:
            candidate = submission.claimed_message_id
        if candidate is None:
            return None
        posted = await self._contexts.read_message(state.record.context_id, candidate)
        if (
            posted is None
            or posted.channel_id != operator_channel_id(state.record.context_id)
            or posted.sender_endpoint_id
            != dashboard_endpoint_id(state.record.context_id)
        ):
            return None
        return posted.message_id

    async def require_code_operation_held(
        self,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
        name: ContextHostOperation,
    ) -> ContextState:
        self._coordinator.require_held()
        await self._configurations.require_context_access_held(context_id)
        state = await self._contexts.current(context_id)
        operation = state.current_operations.get(operation_id)
        if (
            operation is None
            or calling_code(state, operation) is None
            or operation.origin != origin
            or operation.phase is not OperationPhase.EXECUTING
            or operation.request.name != name
        ):
            raise ContextAccessDenied(f"{name} requires its current CodeRun operation")
        return state

    async def request_cancel_from_code(
        self,
        context_id: ContextId,
        receiver_id: ContextId,
        work_item_id: WorkItemId,
        *,
        operation_id: OperationId,
        reason: str | None,
        occurred_at: OccurredAt,
    ) -> WorkItemRecord:
        async with self._coordinator.hold():
            await self._configurations.require_context_access_held(receiver_id)
            return await self._delegations.request_cancel_held(
                context_id,
                receiver_id,
                work_item_id,
                intent=str(operation_id),
                reason=reason,
                occurred_at=occurred_at,
            )

    async def _project_delegated_reply(
        self,
        receiver: ContextState,
        personal: ContextState,
        posted: PostedCommunicationMessage,
    ) -> bool:
        """Show an Agent's reply on a delegated request in Personal's conversation.

        The reply's chain reaches either a message the person routed to this
        Agent, which Personal holds under the same id, or the delegated request
        itself, which hangs under the person's original message.
        """

        parent_id = personal.record.context_id
        receiver_id = receiver.record.context_id
        if (
            personal.record.layer is not AgentRole.PERSONAL
            or receiver.record.parent_context_id != parent_id
            or posted.channel_id != parent_context_channel_id(receiver_id, parent_id)
            or posted.sender_endpoint_id != context_endpoint_id(receiver_id)
            or not isinstance(posted.content, TextMessageContent)
        ):
            return False
        delegated = {
            item.delegation.request_message_id: item.delegation
            for item in receiver.work.items
            if item.delegation is not None
            and item.delegation.delegator_context_id == parent_id
        }
        operator = operator_channel_id(parent_id)
        reply_to: MessageId | None = None
        seen: set[MessageId] = set()
        cursor = posted.reply_to
        while cursor is not None and cursor not in seen:
            seen.add(cursor)
            routed = await self._contexts.read_message(parent_id, cursor)
            if routed is not None and routed.channel_id == operator:
                reply_to = routed.message_id
                break
            delegation = delegated.get(cursor)
            if delegation is not None:
                reply_to = delegation.anchor_message_id
                break
            parent = await self._contexts.read_message(receiver_id, cursor)
            cursor = None if parent is None else parent.reply_to
        if reply_to is None or not personal.communication.stores_message(reply_to):
            return False
        command_id = CommandId(
            derive_intent_digest(
                "context.delegated_reply",
                str(receiver_id),
                str(posted.message_id),
                str(parent_id),
            )
        )
        personal_message_id = derive_message_id(command_id, 0)
        if personal.communication.stores_message(personal_message_id):
            return True
        await self._commands.submit_held(
            parent_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=operator,
                    sender_endpoint_id=context_endpoint_id(parent_id),
                    content=posted.content,
                    attachments=await self._copy_message_attachments(
                        posted, receiver_id, parent_id, command_id, posted.occurred_at
                    ),
                    message_id=personal_message_id,
                    occurred_at=posted.occurred_at,
                    reply_to=reply_to,
                    origin=None,
                ),
            ),
            deadline=self._deadline(),
        )
        return True

    async def _copy_message_attachments(
        self,
        posted: PostedCommunicationMessage,
        source_id: ContextId,
        target_id: ContextId,
        command_id: CommandId,
        occurred_at: OccurredAt,
    ) -> tuple[ResourceAttachment, ...]:
        attachments = []
        for attachment in posted.attachments:
            source = self._resources(source_id)
            record = source.resolve_record(attachment.resource_id)
            resource_id = await self._resources(target_id).register(
                idempotency_key=IdempotencyKey(
                    derive_intent_digest(
                        "context.received.file",
                        str(command_id),
                        str(attachment.resource_id),
                    )
                ),
                data=source.read(attachment.resource_id),
                media_type=record.media_type,
                occurred_at=occurred_at,
            )
            attachments.append(
                ResourceAttachment(resource_id=resource_id, name=attachment.name)
            )
        return tuple(attachments)

    async def personal_request_delegations(
        self,
        workspace_id: ContextId,
        parent_id: ContextId,
        request_ids: frozenset[MessageId],
    ) -> tuple[PersonalRequestDelegation, ...]:
        """The WorkItems of one Workspace that answer the given Personal requests.

        A Workspace that cannot be read keeps the delegations Personal
        recorded for it, each carrying why it cannot be read.
        """

        async with self._coordinator.hold():
            try:
                await self._configurations.require_context_access_held(parent_id)
            except ContextAccessDenied:
                return ()
            personal = await self._contexts.current(parent_id)
            sent = [
                (record.anchor_message_id, record)
                for record in personal.delegations
                if record.receiver_context_id == workspace_id
                and record.anchor_message_id is not None
                and record.anchor_message_id in request_ids
            ]
            if not sent:
                return ()
            try:
                await self._configurations.require_context_access_held(workspace_id)
                workspace = await self._contexts.current(workspace_id)
            except ContextAccessDenied:
                return ()
            except ContextRuntimeUnavailableError as unavailable:
                return tuple(
                    PersonalRequestDelegation(request_id, record, None, unavailable)
                    for request_id, record in sent
                )
            return tuple(
                PersonalRequestDelegation(request_id, record, item, None)
                for request_id, record in sent
                if (item := workspace.work.get(record.work_item_id)) is not None
            )

    async def cancel_workspace_delegation(
        self,
        workspace_id: ContextId,
        request_id: MessageId,
        work_id: WorkItemId,
        *,
        idempotency_key: IdempotencyKey,
        occurred_at: OccurredAt,
    ) -> None:
        """Cancel, for the person, a WorkItem delegated under their request."""

        async with self._coordinator.hold():
            await self._configurations.require_context_access_held(workspace_id)
            workspace = await self._contexts.current(workspace_id)
            parent_id = workspace.record.parent_context_id
            if parent_id is None:
                raise LookupError("Personal delegation is absent")
            await self._configurations.require_context_access_held(parent_id)
            personal = await self._contexts.current(parent_id)
            if personal.record.layer is not AgentRole.PERSONAL or not any(
                record.receiver_context_id == workspace_id
                and record.work_item_id == work_id
                and record.anchor_message_id == request_id
                for record in personal.delegations
            ):
                raise LookupError("WorkItem does not belong to the Personal request")
            item = workspace.work.require(work_id)
            if item.phase.is_terminal:
                return
            command_id = CommandId(
                derive_intent_digest(
                    "work.delegation.cancel",
                    str(idempotency_key),
                    str(request_id),
                    str(workspace_id),
                    str(work_id),
                )
            )
            await self._commands.submit_held(
                workspace_id,
                Command(
                    command_id=command_id,
                    name=CANCEL_WORK,
                    data=CancelWorkItem(
                        work_item_id=work_id,
                        reason=WorkCancellationReason.REQUESTED,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=occurred_at,
                    ),
                ),
                deadline=self._deadline(),
            )

    async def _forward_context_messages(self, state: ContextState) -> None:
        source_context_id = state.record.context_id
        targets_by_channel = {}
        for channel in state.communication.channels:
            channel_id = channel.definition.channel_id
            member_ids = tuple(
                member.endpoint_id
                for member in state.communication.memberships
                if member.channel_id == channel_id
            )
            endpoints = tuple(
                state.communication.endpoint(member).endpoint for member in member_ids
            )
            targets = tuple(
                endpoint.descriptor.context_id
                for endpoint in endpoints
                if isinstance(endpoint.descriptor, ContextEndpointDescriptor)
                and endpoint.descriptor.context_id != source_context_id
            )
            if targets:
                targets_by_channel[channel_id] = (
                    channel,
                    member_ids,
                    endpoints,
                    targets,
                )
        if not targets_by_channel:
            return
        # A receiver holds the Messages of a Channel it was handed, in the
        # source's order, and its current view holds the newest of them: each
        # Message of the source after that one is still owed. The source's
        # current view holds a Channel's 20 newest Messages, so fewer held
        # after that one are all there are; only a longer gap, as after a
        # restart that lost forwards, reads the complete state.
        for channel_id, (
            channel,
            member_ids,
            endpoints,
            targets,
        ) in targets_by_channel.items():
            for receiver_id in targets:
                receiver = await self._contexts.current(receiver_id)
                received = receiver.communication.held_channel_messages_after(
                    channel_id, -1
                )
                last = None if not received else received[-1][1].message_id
                through = _handed_through(state.communication, channel_id, last)
                if through is None:
                    state = await self._contexts.snapshot(source_context_id)
                    through = _handed_through(state.communication, channel_id, last)
                    if through is None:
                        raise RuntimeError(
                            "A complete communication state knows every order"
                        )
                owed = tuple(
                    posted
                    for _, posted in state.communication.held_channel_messages_after(
                        channel_id, through
                    )
                )
                await self._forward_owed(
                    state,
                    receiver_id,
                    owed,
                    channel=channel,
                    member_ids=member_ids,
                    endpoints=endpoints,
                )

    async def _forward_owed(
        self,
        state: ContextState,
        receiver_id: ContextId,
        owed: tuple[PostedCommunicationMessage, ...],
        *,
        channel: ChannelProjection,
        member_ids: tuple[EndpointId, ...],
        endpoints: tuple[CommunicationEndpoint, ...],
    ) -> None:
        """Hand one receiver the Messages it is owed, while it is open."""

        source_context_id = state.record.context_id
        for posted in owed:
            if posted.addressing is not MessageAddressing.DIRECTED:
                continue
            positioned = await self._contexts.get_message(
                source_context_id, posted.message_id
            )
            if positioned is None or positioned[2].meta.name != MESSAGE_POSTED:
                continue
            _, version, source_message = positioned
            receiver = await self._contexts.current(receiver_id)
            if any(
                delegation.request_message_id == posted.message_id
                for delegation in receiver.delegations
            ):
                # Its delegator already holds this task on its own record.
                continue
            if receiver.record.lifecycle is not ContextLifecycle.OPEN:
                return
            if any(
                item.source_context_id == source_context_id
                and item.source_message_id == posted.message_id
                for item in receiver.conversation_inputs
            ):
                continue
            await self._configurations.require_context_access_held(receiver_id)
            if await self._project_delegated_reply(state, receiver, posted):
                continue
            identity = derive_intent_digest(
                "context.message_received",
                str(source_context_id),
                str(posted.message_id),
                str(receiver_id),
            )
            command_id = CommandId(identity)
            attachments = await self._copy_message_attachments(
                posted,
                source_context_id,
                receiver_id,
                command_id,
                source_message.meta.at,
            )
            await self._commands.submit_held(
                receiver_id,
                Command(
                    command_id=command_id,
                    name=RECEIVE_CONTEXT_MESSAGE,
                    data=ReceiveContextMessage(
                        payload=ContextMessageReceived(
                            context_id=receiver_id,
                            source_context_id=source_context_id,
                            source_message_id=posted.message_id,
                            source_frame=RunInboxFrame(
                                message_id=posted.message_id,
                                schema_version=version,
                                meta=source_message.meta,
                                payload=source_message.data.model_dump(mode="json"),
                            ),
                            channel=channel.definition,
                            endpoints=endpoints,
                            members=member_ids,
                            attachments=attachments,
                            request_flags=posted_flags(
                                await self._configurations.with_flags_of(
                                    state, posting_request(state, posted)
                                ),
                                posted,
                            ),
                            routing=DeliveryRouting(
                                source_context_id=source_context_id,
                                source_message_id=posted.message_id,
                                target_context_id=receiver_id,
                                basis=DeliveryBasis.CHANNEL,
                            ),
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=source_message.meta.at,
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("context-conversation"),
                        ),
                    ),
                ),
                deadline=self._deadline(),
            )

    async def reconcile_idle_maintenance(
        self,
        context_id: ContextId,
        now: OccurredAt,
    ) -> OccurredAt | None:
        """Start Maintenance when it is asked for or the Context is idle.

        A recorded request starts Maintenance as soon as
        no Run is queued or active, whatever the context's size: Maintenance
        reads its tail page by page. A failed Maintenance is not retried for
        the same request; a new request or a new idle period starts another.
        An idle period without a request starts it only for a tail of at least
        `maintenance_idle_min_tail_chars` characters.
        Code still running delays it, unless work waits for this Maintenance.
        """

        async with self._coordinator.hold():
            state = await self._contexts.current(context_id)
            if (
                state.record.lifecycle is not ContextLifecycle.OPEN
                or state.record.paused
                or not (legacy_runs.retained_runs(state) or state.code_runs.admissions)
                or state.code_runs.active_inference() is not None
                or (state.code_runs.pending and not _waits_for_maintenance(state))
                or (not state.code_runs.admissions and steps_ended(state))
                or any(
                    run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
                    and state.code_runs.admission_for_legacy_run(run.invocation.run_id)
                    is None
                    for run in legacy_runs.retained_runs(state)
                )
            ):
                return None
            return await self._native_maintenance(state, now)

    async def _native_maintenance(
        self, state: ContextState, now: OccurredAt
    ) -> OccurredAt | None:
        sections = state.context_sections
        if sections.head.maintenance is not None:
            return None
        context_id = state.record.context_id
        wake: MessageId | None = None
        urgent = [request for request in sections.head.requests if request.urgent]
        if urgent:
            wake = urgent[-1].request_id
        else:
            if state.code_runs.admissions:
                last_admission = state.code_runs.admissions[-1]
                lifecycle = last_admission.lifecycle
                if (
                    lifecycle is None
                    or lifecycle.phase
                    in {
                        InferencePhase.QUEUED,
                        InferencePhase.CANCELLED,
                        InferencePhase.PAUSED,
                    }
                    or last_admission.maintenance
                    or lifecycle.settled_at is None
                    or lifecycle.terminal_message_id is None
                ):
                    return None
                settled_at = lifecycle.settled_at
                wake = lifecycle.terminal_message_id
            else:
                last = legacy_runs.retained_runs(state)[-1]
                if (
                    last.phase in {RunPhase.CANCELLED, RunPhase.PAUSED}
                    or is_idle_maintenance(last.invocation)
                    or awaits_system_recovery(last)
                    or last.settled_at is None
                    or last.transition_message_id is None
                ):
                    return None
                settled_at = last.settled_at
                wake = last.transition_message_id
            if not sections.head.requests and (
                sum(len(entry.text) for entry in sections.tail)
                < self._execution.maintenance_idle_min_tail_chars
                or not sections.tail
            ):
                return None
            due_at = OccurredAt(settled_at + self._execution.maintenance_idle_seconds)
            if now < due_at:
                return due_at
        identity = idle_maintenance_inference_id(context_id, wake)
        if state.code_runs.inference_admission(identity) is not None or any(
            run.invocation.run_id == idle_maintenance_run_id(context_id, wake)
            for run in legacy_runs.retained_runs(state)
        ):
            return None
        try:
            await self._configurations.require_context_access_held(context_id)
            await self._admit_wake(state, wake, now, idle_maintenance=True)
        except ContextAccessDenied:
            return None
        return None

    @staticmethod
    def _directory_occurrence(state: ContextState) -> OccurredAt:
        endpoint_id = state.record.responsible_endpoint_id
        if endpoint_id is None:
            raise ContextCommandRefused("Creation requires a responsible endpoint")
        return state.communication.endpoint(endpoint_id).registered_at

    async def _admit_events(
        self, state: ContextState, events: tuple[ContextConversationInput, ...]
    ) -> None:
        """Admit one inference that reads every one of these waking events."""

        await self._admit_wake(
            state,
            events[0].message_id,
            require_inbox_entry(state, events[0].message_id).at,
            claimed=tuple(item.message_id for item in events[1:]),
        )

    async def _admit_wake(
        self,
        state: ContextState,
        message_id: MessageId,
        occurred_at: OccurredAt,
        *,
        recovery_of: RunId | None = None,
        idle_maintenance: bool = False,
        claimed: tuple[MessageId, ...] = (),
    ) -> None:
        endpoint_id = state.record.responsible_endpoint_id
        if endpoint_id is None:
            raise ContextCommandRefused("Context has no responsible endpoint")
        responsible = state.communication.endpoint(endpoint_id).endpoint.descriptor
        if not isinstance(responsible, ContextEndpointDescriptor):
            raise ContextCommandRefused("Context responsibility is not Context-owned")
        lineage = await self._configurations.lineage_for_held(state)
        configuration = await self._configurations.configuration_for_admission_held(
            state, recovery_of=recovery_of, input_message_id=message_id
        )
        context_id = state.record.context_id
        if idle_maintenance:
            inference_id = idle_maintenance_inference_id(context_id, message_id)
        else:
            inference_id = OperationId(
                derive_intent_digest("context.wake", str(context_id), str(message_id))
            )
        invocation = InferenceInvocation(
            context_id=context_id,
            operation_id=inference_id,
            wake_message_id=message_id,
            recovery_of=recovery_of,
            maintenance=idle_maintenance,
        )
        command_id = CommandId(str(inference_id))
        await self._commands.submit_held(
            state.record.context_id,
            Command(
                command_id=command_id,
                name=ADMIT_INFERENCE,
                data=AdmitInference(
                    invocation=invocation,
                    lineage=lineage,
                    configuration=configuration,
                    responsible=responsible,
                    additional_input_ids=claimed,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context-wake"),
                    ),
                ),
            ),
            deadline=self._deadline(),
        )
