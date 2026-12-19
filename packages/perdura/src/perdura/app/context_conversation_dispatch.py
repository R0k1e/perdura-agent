"""Admit directed canonical input through the same Context command writer."""

import json
from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Protocol

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.context_operations import (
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
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import (
    ContextCommandActorPort,
    ContextCommandAdmission,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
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
    ContextEndpointDescriptor,
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
)
from perdura.kernel.context.commands import (
    AdmitConversationRun,
    AdmitRun,
    AssignConversationInput,
    ContextCommandRefused,
)
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.conversation_projection import (
    code_reply_owns_input,
    conversation_candidate_runs,
    conversation_origin_was_admitted,
    is_completed_blocking_approval_reply,
)
from perdura.kernel.context.definitions import (
    ADMIT_CONVERSATION_RUN,
    ADMIT_RUN,
    ASSIGN_CONVERSATION_INPUT,
)
from perdura.kernel.context.execution_input import (
    WakeReadinessEvidence,
    holds_input_to_judge,
    pending_context_event_origins,
    pending_context_wake_deliveries,
    prove_read_readiness,
    settled_goal_holds_all_pending_input,
)
from perdura.kernel.context.received_message import (
    RECEIVE_CONTEXT_MESSAGE,
    ContextMessageReceived,
    ReceiveContextMessage,
)
from perdura.kernel.context.state import (
    ContextHistoryNotLoaded,
    ContextState,
    CurrentContextState,
)
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.commands import CANCEL_WORK
from perdura.kernel.context.work.messages import WORK_COMPLETED
from perdura.kernel.context.work.models import CancelWorkItem, WorkCompleted
from perdura.kernel.context.work.records import (
    WorkCancellationReason,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.context.workspace_handoff import (
    POST_WORKSPACE_HANDOFF,
    PostWorkspaceHandoff,
    WorkspaceHandoff,
)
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
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.inbox_models import RunInboxFrame
from perdura.kernel.run.maintenance_round import (
    idle_maintenance_run_id,
    is_idle_maintenance,
)
from perdura.kernel.run.models import MUTATING_RUN_PHASES, RunInvocation, RunRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    WorkItemId,
)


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


class ContextWakeActorPort(ContextCommandActorPort, Protocol):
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
        execution_config: StepExecutionConfig,
        resources: Callable[[ContextId], ResourceApplicationService],
    ) -> None:
        self._contexts = contexts
        self._definitions = definitions
        self._commands = commands
        self._configurations = configurations
        self._coordinator = coordinator
        self._deadline = deadline
        self._execution = execution_config
        self._resources = resources
        self._work_completion_positions: dict[ContextId, LogPosition] = {}

    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None:
        async with self._coordinator.hold():
            state = await self._contexts.current(context_id)
            await self._forward_context_messages(state)
            await self._forward_workspace_work_results(state)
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
            if not any(
                run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
                for run in state.runs
            ):
                settled_holds_input = settled_goal_holds_all_pending_input(state)
                readiness: WakeReadinessEvidence | None = None
                if (
                    not settled_holds_input
                    and isinstance(state, CurrentContextState)
                    and holds_input_to_judge(state)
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
                conversations = {
                    item.message_id
                    for item in state.conversation_inputs
                    if item.channel_id is not None
                }
                triggered = {run.invocation.wake_message_id for run in state.runs}
                eligible = (
                    {}
                    if settled_holds_input
                    else {
                        item.message_id: item
                        for item in pending_context_wake_deliveries(
                            state,
                            self._definitions(context_id),
                            readiness=readiness,
                        )
                        if not state.inbox.has_consumed(item.message_id)
                        and item.message_id not in conversations | triggered
                    }
                )
                wake = min(
                    eligible.values(), key=lambda item: int(item.position), default=None
                )
                opening = (
                    (state.record.creation_message_id or state.record.opened_message_id)
                    if not state.runs
                    and (
                        state.record.goal_signature.creator is not None
                        or state.record.creation_message_id is not None
                        or (
                            state.record.layer is not AgentRole.PERSONAL
                            and bool(state.record.goal.strip())
                        )
                    )
                    else None
                )
                resume = (
                    state.record.control_message_id
                    if state.record.control_action is ContextControlAction.RESUME
                    and state.record.control_message_id not in triggered
                    and state.record.control_execution_id is not None
                    and state.run(state.record.control_execution_id).phase
                    is RunPhase.PAUSED
                    else None
                )
                retry = (
                    state.record.control_message_id
                    if state.record.control_action is ContextControlAction.RETRY
                    and state.record.control_message_id not in triggered
                    and state.runs
                    and state.runs[-1].invocation.run_id
                    == state.record.control_execution_id
                    and state.runs[-1].phase is RunPhase.FAILED
                    else None
                )
                pending_conversation = any(
                    item.channel_id is not None
                    and state.communication.posted_message(
                        item.source_message_id
                    ).sender_endpoint_id
                    != context_endpoint_id(context_id)
                    and item.assigned_run_id is None
                    and not item.code_reply_consumed
                    and not conversation_origin_was_admitted(
                        state,
                        RunCommunicationOrigin(
                            channel_id=item.channel_id,
                            source_context_id=item.source_context_id,
                            message_id=item.source_message_id,
                        ),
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
                elif wake is not None:
                    await self._admit_wake(
                        state,
                        wake.message_id,
                        state.inbox.frame(wake.message_id).meta.at,
                    )
                elif (
                    event_input := next(
                        iter(
                            pending_context_event_origins(
                                state, self._definitions(context_id)
                            )
                        ),
                        None,
                    )
                ) is not None:
                    await self._admit_wake(
                        state,
                        event_input.message_id,
                        state.inbox.frame(event_input.message_id).meta.at,
                    )
                elif state.runs and awaits_system_recovery(state.runs[-1]):
                    failed = state.runs[-1]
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
                elif opening is not None and not (
                    pending_conversation and state.record.layer is AgentRole.WORKSPACE
                ):
                    await self._admit_wake(
                        state, opening, self._directory_occurrence(state)
                    )
                state = await self._contexts.current(context_id)
            for pending in state.conversation_inputs:
                if pending.channel_id is None or pending.assigned_run_id is not None:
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
                if (
                    actual.channel_id is None
                    or actual.assigned_run_id is not None
                    or actual.code_reply_consumed
                ):
                    continue
                previous_runs = tuple(
                    str(delivery.run_id)
                    for delivery in current.inbox.deliveries_of_message(
                        actual.message_id
                    )
                )
                posted = current.communication.posted_message(actual.source_message_id)
                if is_completed_blocking_approval_reply(
                    current, posted
                ) or code_reply_owns_input(current, posted):
                    continue
                candidates = conversation_candidate_runs(current, posted)
                if len(candidates) > 1 or (
                    not candidates
                    and any(run.phase in MUTATING_RUN_PHASES for run in current.runs)
                ):
                    continue
                origin = RunCommunicationOrigin(
                    channel_id=actual.channel_id,
                    source_context_id=actual.source_context_id,
                    message_id=actual.source_message_id,
                )
                if not candidates and conversation_origin_was_admitted(current, origin):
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
                            current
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
                    invocation = RunInvocation(
                        context_id=context_id,
                        run_id=RunId(f"conversation-{identity}"),
                        operation_id=OperationId(f"conversation-{identity}"),
                        communication_origin=origin,
                        wake_message_id=(
                            current.record.control_message_id
                            if current.record.control_action
                            is ContextControlAction.RESUME
                            and not any(
                                run.invocation.wake_message_id
                                == current.record.control_message_id
                                for run in current.runs
                            )
                            else None
                        ),
                    )
                    command_id = derive_downstream_command_id(
                        actual.message_id, ADMIT_CONVERSATION_RUN
                    )
                    if previous_runs:
                        command_id = CommandId(
                            derive_intent_digest(
                                "conversation-admission",
                                str(actual.message_id),
                                *previous_runs,
                            )
                        )
                    command = Command(
                        command_id=command_id,
                        name=ADMIT_CONVERSATION_RUN,
                        data=AdmitConversationRun(
                            invocation=invocation,
                            configuration=configuration,
                            system_recovery_ceiling=self._execution.max_system_recovery_restarts,
                            responsible=responsible,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=posted.occurred_at,
                            source=source,
                        ),
                    )
                await self._commands.submit_held(
                    context_id, command, deadline=self._deadline()
                )

    async def send_from_code_operation(
        self,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
        request: ContextSendRequest,
        attach: Callable[
            [CommandId, OccurredAt], Awaitable[tuple[ResourceAttachment, ...]]
        ]
        | None = None,
    ) -> MessageId:
        state = await self._contexts.current(context_id)
        claim = (
            state.code_runs.running_claim(origin.claim_message_id)
            if isinstance(origin, CodeRunOperationOrigin)
            else None
        )
        operation = state.current_operations.get(operation_id)
        if (
            not isinstance(origin, CodeRunOperationOrigin)
            or claim is None
            or claim.claim_id != origin.claim_message_id
            or operation is None
            or operation.origin != origin
            or operation.phase is not OperationPhase.EXECUTING
            or operation.request.name != ContextHostOperation.SEND
            or ContextSendRequest.model_validate(operation.request.arguments) != request
        ):
            raise ContextAccessDenied(
                "Workspace handoff requires its current CodeRun operation"
            )
        return await self.handoff_from_code(
            claim=claim,
            operation_id=operation_id,
            workspace_context_id=request.context_id,
            instruction=request.message,
            attach=attach,
        )

    async def handoff_from_code(
        self,
        *,
        claim: CodeRunClaim,
        operation_id: OperationId,
        workspace_context_id: ContextId,
        instruction: str,
        attach: Callable[
            [CommandId, OccurredAt], Awaitable[tuple[ResourceAttachment, ...]]
        ]
        | None = None,
    ) -> MessageId:
        """Route using the current code claim's own conversation anchor."""
        async with self._coordinator.hold():
            await self._configurations.require_context_access_held(claim.context_id)
            personal = await self._contexts.current(claim.context_id)
            queue = personal.code_runs
            if (
                queue.running_claim(claim.claim_id) != claim
                or claim.goal_revision != queue.goal_revision.value
                or queue.submission(claim.code_run_id) is None
            ):
                raise ContextAccessDenied(
                    "Workspace handoff requires a current CodeRun claim"
                )
            submission = queue.submission(claim.code_run_id)
            if submission is None:
                raise ContextAccessDenied(
                    "Workspace handoff requires a current CodeRun claim"
                )
            anchor = submission.conversation_reply_to
            if submission.inference_origin is None or anchor is None:
                raise ContextAccessDenied(
                    "Workspace handoff requires an anchored inference"
                )
            return await self._post_handoff_held(
                personal,
                operation_id,
                workspace_context_id,
                anchor,
                instruction,
                attach,
            )

    async def _post_handoff_held(
        self,
        personal: ContextState,
        operation_id: OperationId,
        workspace_context_id: ContextId,
        dashboard_request_id: MessageId,
        instruction: str,
        attach: Callable[
            [CommandId, OccurredAt], Awaitable[tuple[ResourceAttachment, ...]]
        ]
        | None,
    ) -> MessageId:
        personal_context_id = personal.record.context_id
        await self._configurations.require_context_access_held(workspace_context_id)
        request = personal.communication.posted_message(dashboard_request_id)
        if (
            personal.record.layer is not AgentRole.PERSONAL
            or personal.record.lifecycle is not ContextLifecycle.OPEN
            or request.channel_id != operator_channel_id(personal_context_id)
            or request.sender_endpoint_id != dashboard_endpoint_id(personal_context_id)
        ):
            raise ContextAccessDenied(
                "Workspace handoff requires a Personal Dashboard request"
            )
        workspace = await self._contexts.current(workspace_context_id)
        channel_id = parent_context_channel_id(
            workspace_context_id, personal_context_id
        )
        if (
            workspace.record.parent_context_id != personal_context_id
            or workspace.record.layer is not AgentRole.WORKSPACE
            or not workspace.communication.is_member(
                channel_id, context_endpoint_id(personal_context_id)
            )
        ):
            raise ContextAccessDenied(
                "Workspace handoff requires the Personal Context's own channel"
            )
        policy = await self._configurations.runtime_file_policy(personal)
        channel = PermissionRequirement(
            object=ChannelPermissionObject(
                instance_id=policy.instance_id,
                context_id=workspace_context_id,
                channel_id=channel_id,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        target_policy = await self._configurations.runtime_file_policy(workspace)
        for selected_policy in (policy, target_policy):
            decision = selected_policy.resolve((channel,), ownership=(channel,))
            if not decision.permits_effect:
                raise PermissionDeniedError(
                    tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                    refusal=decision.refusal,
                )
        command_id = CommandId(
            derive_intent_digest(
                "workspace.handoff",
                str(personal_context_id),
                str(workspace_context_id),
                str(dashboard_request_id),
                str(operation_id),
            )
        )
        handoff_id = derive_message_id(command_id, 0)
        workspace_message_id = derive_message_id(command_id, 1)
        await self._commands.submit_held(
            workspace_context_id,
            Command(
                command_id=command_id,
                name=POST_WORKSPACE_HANDOFF,
                data=PostWorkspaceHandoff(
                    handoff=WorkspaceHandoff(
                        personal_context_id=personal_context_id,
                        workspace_context_id=workspace_context_id,
                        dashboard_request_id=dashboard_request_id,
                        workspace_message_id=workspace_message_id,
                    ),
                    instruction=instruction,
                    attachments=()
                    if attach is None
                    else await attach(command_id, request.occurred_at),
                    occurred_at=request.occurred_at,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("personal-handoff"),
                    ),
                    message_id=handoff_id,
                ),
            ),
            deadline=self._deadline(),
        )
        return workspace_message_id

    async def _project_routed_workspace_reply(
        self,
        workspace: ContextState,
        personal: ContextState,
        posted: PostedCommunicationMessage,
    ) -> bool:
        parent_id = personal.record.context_id
        workspace_id = workspace.record.context_id
        if (
            personal.record.layer is not AgentRole.PERSONAL
            or workspace.record.layer is not AgentRole.WORKSPACE
            or workspace.record.parent_context_id != parent_id
            or posted.channel_id != parent_context_channel_id(workspace_id, parent_id)
            or posted.sender_endpoint_id != context_endpoint_id(workspace_id)
            or posted.reply_to is None
            or not isinstance(posted.content, TextMessageContent)
        ):
            return False
        handoff = await self._workspace_handoff(
            workspace_id, parent_id, posted.reply_to
        )
        if handoff is None:
            return False
        command_id = CommandId(
            derive_intent_digest(
                "workspace.handoff.reply",
                str(workspace_id),
                str(posted.message_id),
                str(parent_id),
            )
        )
        personal_message_id = derive_message_id(command_id, 0)
        if message_by_id(personal.communication, personal_message_id) is not None:
            return True
        await self._commands.submit_held(
            parent_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=operator_channel_id(parent_id),
                    sender_endpoint_id=context_endpoint_id(parent_id),
                    content=posted.content,
                    attachments=await self._copy_message_attachments(
                        posted, workspace_id, parent_id, command_id, posted.occurred_at
                    ),
                    message_id=personal_message_id,
                    occurred_at=posted.occurred_at,
                    reply_to=handoff.dashboard_request_id,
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

    async def _workspace_handoff(
        self, workspace_id: ContextId, parent_id: ContextId, anchor: MessageId
    ) -> WorkspaceHandoff | None:
        thread = await self._contexts.get_message(workspace_id, anchor)
        if thread is None or (handoff_id := thread[2].meta.caused_by) is None:
            return None
        if thread[2].meta.name != MESSAGE_POSTED:
            return None
        retained = await self._contexts.get_message(workspace_id, handoff_id)
        if retained is None or not isinstance(
            handoff := retained[2].data, WorkspaceHandoff
        ):
            return None
        if (
            handoff.personal_context_id,
            handoff.workspace_context_id,
            handoff.workspace_message_id,
        ) != (parent_id, workspace_id, anchor):
            raise ValueError("Workspace reply does not match its recorded handoff")
        return handoff

    async def work_handoff_held(
        self, workspace: ContextState, work_item_id: WorkItemId, parent_id: ContextId
    ) -> WorkspaceHandoff | None:
        """The exact delegation this Workspace WorkItem cites for its parent."""
        self._coordinator.require_held()
        if workspace.record.parent_context_id != parent_id:
            return None
        item = workspace.work.require(work_item_id)
        workspace_id = workspace.record.context_id
        cited: WorkspaceHandoff | None = None
        for anchor in dict.fromkeys(ref.message_id for ref in item.refs):
            handoff = await self._workspace_handoff(workspace_id, parent_id, anchor)
            if handoff is not None:
                if cited is not None:
                    return None
                cited = handoff
        if cited is not None or item.created_by_run_id is None:
            return cited
        anchor = self._workspace_work_origins(workspace, parent_id).get(
            item.created_by_run_id
        )
        if anchor is None:
            return None
        return await self._workspace_handoff(workspace_id, parent_id, anchor)

    async def workspace_work_handoffs(
        self,
        workspace_id: ContextId,
        parent_id: ContextId,
        request_ids: frozenset[MessageId],
    ) -> tuple[tuple[WorkspaceHandoff, WorkItemRecord], ...]:
        async with self._coordinator.hold():
            try:
                await self._configurations.require_context_access_held(workspace_id)
            except ContextAccessDenied:
                return ()
            workspace = await self._contexts.current(workspace_id)
            if workspace.record.layer is not AgentRole.WORKSPACE:
                return ()
            found = []
            for item in workspace.work.items:
                handoff = await self.work_handoff_held(
                    workspace, item.work_item_id, parent_id
                )
                if handoff is not None and handoff.dashboard_request_id in request_ids:
                    found.append((handoff, item))
            return tuple(found)

    async def cancel_workspace_delegation(
        self,
        workspace_id: ContextId,
        request_id: MessageId,
        work_id: WorkItemId,
        *,
        idempotency_key: IdempotencyKey,
        occurred_at: OccurredAt,
    ) -> None:
        async with self._coordinator.hold():
            await self._configurations.require_context_access_held(workspace_id)
            workspace = await self._contexts.current(workspace_id)
            parent_id = workspace.record.parent_context_id
            if workspace.record.layer is not AgentRole.WORKSPACE or parent_id is None:
                raise LookupError("Personal delegation is absent")
            await self._configurations.require_context_access_held(parent_id)
            if (
                await self._contexts.current(parent_id)
            ).record.layer is not AgentRole.PERSONAL:
                raise LookupError("Personal delegation is absent")
            handoff = await self.work_handoff_held(workspace, work_id, parent_id)
            if handoff is None or handoff.dashboard_request_id != request_id:
                raise LookupError("WorkItem does not belong to the Personal request")
            item = workspace.work.require(work_id)
            if item.phase is WorkPhase.CANCELLED:
                return
            command_id = CommandId(
                derive_intent_digest(
                    "workspace.handoff.cancel",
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

    @staticmethod
    def _workspace_work_origins(
        workspace: ContextState, parent_id: ContextId
    ) -> dict[RunId, MessageId]:
        channel = parent_context_channel_id(workspace.record.context_id, parent_id)
        return {
            run.invocation.run_id: origin.message_id
            for run in workspace.runs
            if (origin := run.invocation.communication_origin) is not None
            and origin.channel_id == channel
            and run.permission_goal_epoch == workspace.record.permission_goal_epoch
        }

    async def _forward_workspace_work_results(self, workspace: ContextState) -> None:
        workspace_id = workspace.record.context_id
        parent_id = workspace.record.parent_context_id
        if workspace.record.layer is not AgentRole.WORKSPACE or parent_id is None:
            return
        origins = self._workspace_work_origins(workspace, parent_id)
        request_ids = frozenset(origins.values())
        anchors: dict[WorkItemId, MessageId] = {}
        for item in workspace.work.items:
            cited = {
                ref.message_id for ref in item.refs if ref.message_id in request_ids
            }
            if len(cited) == 1:
                anchors[item.work_item_id] = next(iter(cited))
            elif (
                not cited
                and item.created_by_run_id is not None
                and (origin_anchor := origins.get(item.created_by_run_id)) is not None
            ):
                anchors[item.work_item_id] = origin_anchor
        if not anchors:
            return
        personal = await self._contexts.current(parent_id)
        if (
            personal.record.layer is not AgentRole.PERSONAL
            or personal.record.lifecycle is not ContextLifecycle.OPEN
        ):
            return
        try:
            await self._configurations.require_context_access_held(workspace_id)
            await self._configurations.require_context_access_held(parent_id)
        except ContextAccessDenied:
            return
        after = self._work_completion_positions.get(workspace_id, LogPosition(0))
        while page := await self._contexts.read_by_name(
            workspace_id, WORK_COMPLETED, after=after, limit=64
        ):
            for position, _, message in page:
                completed = message.data
                if not isinstance(completed, WorkCompleted):
                    raise ValueError("Expected a canonical WorkItem completion")
                anchor = anchors.get(completed.work_item_id)
                if anchor is not None:
                    handoff = await self._workspace_handoff(
                        workspace_id, parent_id, anchor
                    )
                    if handoff is not None:
                        await self._post_workspace_work_result(
                            workspace,
                            personal,
                            handoff,
                            completed,
                            message.meta.id,
                            message.meta.at,
                        )
                self._work_completion_positions[workspace_id] = after = position

    async def _post_workspace_work_result(
        self,
        workspace: ContextState,
        personal: ContextState,
        handoff: WorkspaceHandoff,
        completion: WorkCompleted,
        completion_id: MessageId,
        occurred_at: OccurredAt,
    ) -> None:
        workspace_id = workspace.record.context_id
        parent_id = personal.record.context_id
        command_id = CommandId(
            derive_intent_digest(
                "workspace.handoff.work-result",
                str(workspace_id),
                str(completion_id),
                str(parent_id),
            )
        )
        message_id = derive_message_id(command_id, 0)
        if message_by_id(personal.communication, message_id) is not None:
            return
        attachments = []
        publication = completion.publication
        item = workspace.work.require(completion.work_item_id)
        title = item.goal
        if publication is not None:
            title = publication.title or title
            source = self._resources(workspace_id)
            target = self._resources(parent_id)
            for ref in publication.refs:
                resource = workspace.results.resolve(ref).file.resource
                record = source.resolve_record(resource.resource_id)
                resource_id = await target.register(
                    idempotency_key=IdempotencyKey(
                        derive_intent_digest(
                            "workspace.handoff.result-file",
                            str(command_id),
                            str(ref.version_id),
                        )
                    ),
                    data=source.read(resource.resource_id),
                    media_type=record.media_type,
                    occurred_at=occurred_at,
                )
                attachments.append(
                    ResourceAttachment(resource_id=resource_id, name=resource.name)
                )
        await self._commands.submit_held(
            parent_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=operator_channel_id(parent_id),
                    sender_endpoint_id=context_endpoint_id(parent_id),
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=title
                    ),
                    attachments=tuple(attachments),
                    message_id=message_id,
                    occurred_at=occurred_at,
                    reply_to=handoff.dashboard_request_id,
                    origin=None,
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
        for posted in state.communication.messages:
            if posted.addressing is not MessageAddressing.DIRECTED:
                continue
            channel_targets = targets_by_channel.get(posted.channel_id)
            if channel_targets is None:
                continue
            channel, member_ids, endpoints, targets = channel_targets
            positioned = await self._contexts.get_message(
                source_context_id, posted.message_id
            )
            if positioned is None or positioned[2].meta.name != MESSAGE_POSTED:
                continue
            _, version, source_message = positioned
            if source_message.meta.caused_by is not None and posted.reply_to is None:
                origin = await self._contexts.get_message(
                    source_context_id, source_message.meta.caused_by
                )
                if origin is not None and isinstance(
                    handoff := origin[2].data, WorkspaceHandoff
                ):
                    if handoff.workspace_message_id == posted.message_id:
                        continue
            for receiver_id in targets:
                receiver = await self._contexts.current(receiver_id)
                if receiver.record.lifecycle is not ContextLifecycle.OPEN or any(
                    item.source_context_id == source_context_id
                    and item.source_message_id == posted.message_id
                    for item in receiver.conversation_inputs
                ):
                    continue
                await self._configurations.require_context_access_held(receiver_id)
                if await self._project_routed_workspace_reply(state, receiver, posted):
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
        fits: Callable[[ContextState, RunRecord], bool],
        *,
        native: bool = False,
    ) -> OccurredAt | None:
        """Start Maintenance when it is asked for or the Context is idle.

        On the native runtime a recorded request starts Maintenance as soon as
        no Run is queued or active, whatever the context's size: Maintenance
        reads its tail page by page. A failed Maintenance is not retried for
        the same request; a new request or a new idle period starts another.
        """

        async with self._coordinator.hold():
            state = await self._contexts.current(context_id)
            if (
                state.record.lifecycle is not ContextLifecycle.OPEN
                or state.record.paused
                or state.record.goal_outcome is not None
                or not state.runs
                or state.code_runs.pending
                or any(
                    run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
                    for run in state.runs
                )
            ):
                return None
            if native:
                return await self._native_maintenance(state, now)
            last = state.runs[-1]
            settlement = last.transition_message_id
            native_conversation = (
                last.phase is RunPhase.SUCCEEDED
                and last.invocation.communication_origin is not None
                and not last.step_ids
            )
            if (
                last.phase in {RunPhase.CANCELLED, RunPhase.PAUSED}
                or is_idle_maintenance(last.invocation)
                or awaits_system_recovery(last)
                or last.settled_at is None
                or (
                    state.record.control_action is ContextControlAction.CANCEL
                    and state.record.control_occurred_at is not None
                    and last.settled_at <= state.record.control_occurred_at
                )
                or settlement is None
                or (
                    not native_conversation
                    and not state.has_normal_steps_since_maintenance()
                )
            ):
                return None
            due_at = OccurredAt(
                last.settled_at + self._execution.maintenance_idle_seconds
            )
            if now < due_at:
                return due_at
            try:
                await self._configurations.require_context_access_held(context_id)
                await self._admit_wake(
                    state, settlement, now, idle_maintenance_fits=fits
                )
            except ContextAccessDenied:
                return None
            return None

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
            last = state.runs[-1]
            if (
                last.phase in {RunPhase.CANCELLED, RunPhase.PAUSED}
                or is_idle_maintenance(last.invocation)
                or awaits_system_recovery(last)
                or last.settled_at is None
                or last.transition_message_id is None
                or not (sections.tail or sections.head.requests)
            ):
                return None
            due_at = OccurredAt(
                last.settled_at + self._execution.maintenance_idle_seconds
            )
            if now < due_at:
                return due_at
            wake = last.transition_message_id
        if any(
            run.invocation.run_id == idle_maintenance_run_id(context_id, wake)
            for run in state.runs
        ):
            return None
        try:
            await self._configurations.require_context_access_held(context_id)
            await self._admit_wake(
                state, wake, now, idle_maintenance_fits=lambda _state, _run: True
            )
        except ContextAccessDenied:
            return None
        return None

    @staticmethod
    def _directory_occurrence(state: ContextState) -> OccurredAt:
        endpoint_id = state.record.responsible_endpoint_id
        if endpoint_id is None:
            raise ContextCommandRefused("Creation requires a responsible endpoint")
        return state.communication.endpoint(endpoint_id).registered_at

    async def _admit_wake(
        self,
        state: ContextState,
        message_id: MessageId,
        occurred_at: OccurredAt,
        *,
        recovery_of: RunId | None = None,
        idle_maintenance_fits: Callable[[ContextState, RunRecord], bool] | None = None,
    ) -> None:
        endpoint_id = state.record.responsible_endpoint_id
        if endpoint_id is None:
            raise ContextCommandRefused("Context has no responsible endpoint")
        responsible = state.communication.endpoint(endpoint_id).endpoint.descriptor
        if not isinstance(responsible, ContextEndpointDescriptor):
            raise ContextCommandRefused("Context responsibility is not Context-owned")
        lineage = await self._configurations.lineage_for_held(state)
        configuration = await self._configurations.configuration_for_admission_held(
            state, recovery_of=recovery_of
        )
        context_id = state.record.context_id
        if idle_maintenance_fits is None:
            run_id = RunId(
                derive_intent_digest("context.wake", str(context_id), str(message_id))
            )
        else:
            run_id = idle_maintenance_run_id(context_id, message_id)
        invocation = RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId(str(run_id)),
            wake_message_id=message_id,
            recovery_of=recovery_of,
        )
        if idle_maintenance_fits is not None:
            admitted = admit_run(
                state,
                invocation,
                lineage,
                configuration=configuration,
                responsible=responsible,
                system_recovery_ceiling=self._execution.max_system_recovery_restarts,
            )
            if not idle_maintenance_fits(state, admitted.run(run_id)):
                return
        command_id = CommandId(str(run_id))
        await self._commands.submit_held(
            state.record.context_id,
            Command(
                command_id=command_id,
                name=ADMIT_RUN,
                data=AdmitRun(
                    invocation=invocation,
                    lineage=lineage,
                    configuration=configuration,
                    responsible=responsible,
                    system_recovery_ceiling=self._execution.max_system_recovery_restarts,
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
