"""The complete Context owns pending-frame coverage and exact Run assignment."""

import pytest
from helpers.communication_state import complete_communication
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.context_execution import read_responsible
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    exit_command,
    project_context_batch,
)
from helpers.historical_step_commands import RECORD_STEP_EXIT
from helpers.native_approval_contracts import resolve_native_approval
from helpers.python_values import python_value_ref
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PluginBindingPermissionObject,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.commands import (
    AdmitConversationRun,
    ContextCommandRefused,
)
from perdura.kernel.context.conversation import (
    ContextConversationInput,
    RunCommunicationOrigin,
)
from perdura.kernel.context.conversation_projection import (
    is_completed_blocking_approval_reply,
    reconcile_settled_conversation_input,
)
from perdura.kernel.context.definitions import ADMIT_CONVERSATION_RUN
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.commands import RunReturn
from perdura.kernel.run.inbox_models import RunInboxFrame, RunInboxState
from perdura.kernel.run.messages import RUN_FAILED, RunChanged
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
)


@pytest.mark.parametrize("waits_for_decision", (True, False))
def test_an_answer_cannot_automatically_admit_another_run_for_the_same_origin(
    waits_for_decision: bool,
) -> None:
    state = resolve_native_approval(
        ApprovalDecision.APPROVE,
        (
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=PluginBindingPermissionObject(
                            instance_id=InstanceId("local"),
                            context_id=CONTEXT_ID,
                            package_name="transport",
                        ),
                        level=PermissionLevel.READ_WRITE,
                    ),
                ),
                reason="Control transport",
            ),
        ),
        waits_for_decision=waits_for_decision,
    ).after
    owner_id = state.conversation_inputs[0].assigned_run_id
    assert owner_id is not None
    reply = state.communication.posted_message(
        state.conversation_inputs[0].source_message_id
    )
    assert not is_completed_blocking_approval_reply(state, reply)

    def fail_receiver(current: ContextState, run_id: RunId) -> ContextState:
        failed = run_by_id(current, run_id).model_copy(
            update={
                "phase": RunPhase.FAILED,
            }
        )
        current = current.with_execution(failed)
        source = RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test"),
        )
        current = reconcile_settled_conversation_input(
            current,
            Message(
                meta=MessageMeta(
                    id=MessageId(f"failed-{run_id}"),
                    name=RUN_FAILED,
                    at=OccurredAt(8),
                    source=source,
                ),
                data=RunChanged(run=failed),
            ),
        )
        # The Run's native Inference ends with it.
        active = current.code_runs.active_inference()
        if active is None:
            return current
        termination = next(
            item for item in commands if item.name == TERMINATE_INFERENCE
        )
        return project_context_batch(
            current,
            termination.decision(
                TerminateInference(
                    context_id=current.record.context_id,
                    inference_id=active.origin.operation_id,
                    phase=InferencePhase.CANCELLED,
                    message_id=MessageId(f"ended-{run_id}"),
                    occurred_at=OccurredAt(8),
                    source=source,
                ),
                current,
            ),
        )

    commands = context_commands(ExecutionConfig(runtime_operation_timeout_seconds=30))
    original_request = state.communication.posted_message(MessageId("approval-request"))
    post_definition = next(item for item in commands if item.name == POST_MESSAGE)
    request_y = PostCommunicationMessage(
        channel_id=original_request.channel_id,
        sender_endpoint_id=original_request.sender_endpoint_id,
        content=original_request.content,
        attachments=(),
        reply_to=None,
        message_id=MessageId("request-y"),
        occurred_at=OccurredAt(5),
        origin=original_request.origin,
    )
    state = project_context_batch(state, post_definition.decision(request_y, state))
    exit_definition = next(item for item in commands if item.name == RECORD_STEP_EXIT)
    state = project_context_batch(
        state,
        exit_definition.decision(
            exit_command(transition=RunReturn(value=python_value_ref("finished"))),
            state,
        ),
    )
    pending = state.conversation_inputs[0]
    assert is_completed_blocking_approval_reply(state, reply) == waits_for_decision
    if waits_for_decision:
        assert pending.assigned_run_id == owner_id
        return
    assert pending.assigned_run_id is None
    definition = next(item for item in commands if item.name == ADMIT_CONVERSATION_RUN)

    def admission(identity: str, current: ContextState) -> AdmitConversationRun:
        return AdmitConversationRun(
            invocation=RunInvocation(
                context_id=current.record.context_id,
                run_id=RunId(identity),
                operation_id=OperationId(identity),
                communication_origin=RunCommunicationOrigin(
                    source_context_id=current.record.context_id,
                    channel_id=pending.channel_id,
                    message_id=pending.source_message_id,
                ),
            ),
            configuration=resolve_context(ContextLineage(nodes=(current.record,))),
            responsible=read_responsible(current),
            message_id=MessageId(f"admitted-{identity}"),
            occurred_at=OccurredAt(9),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
            system_recovery_ceiling=3,
        )

    first = admission("first-answer-receiver", state)
    state = project_context_batch(state, definition.decision(first, state))
    state = fail_receiver(state, first.invocation.run_id)
    assert state.conversation_inputs[0].assigned_run_id is None
    duplicate_state = state

    response_definition = next(
        item for item in commands if item.name == RESOLVE_INTERACTION
    )
    answer_y = ResolveInteraction(
        context_id=state.record.context_id,
        run_id=owner_id,
        channel_id=pending.channel_id,
        sender_endpoint_id=dashboard_endpoint_id(state.record.context_id),
        request_message_id=MessageId("request-y"),
        response_message_id=MessageId("answer-y"),
        response=ApprovalResponse(
            intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
        ),
        occurred_at=OccurredAt(11),
        policy_message_ids=(MessageId("answer-y-policy"),),
        secret_bindings=(),
    )
    # The request outlives its Run: the Context that asked still takes it.
    assert response_definition.decision(answer_y, state)
    answer_y = answer_y.model_copy(
        update={
            "response": ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.DENY
            ),
            "policy_message_ids": (),
        }
    )
    state = project_context_batch(state, response_definition.decision(answer_y, state))
    assert state.record.declarations.permissions.rules == ()
    different = admission("different-answer-receiver", state)
    different = different.model_copy(
        update={
            "invocation": different.invocation.model_copy(
                update={
                    "communication_origin": RunCommunicationOrigin(
                        source_context_id=state.record.context_id,
                        channel_id=pending.channel_id,
                        message_id=MessageId("answer-y"),
                    )
                }
            )
        }
    )
    state = project_context_batch(state, definition.decision(different, state))
    original_answer = next(
        item
        for item in state.conversation_inputs
        if item.message_id == pending.message_id
    )
    assert original_answer.assigned_run_id == different.invocation.run_id
    with pytest.raises(ContextCommandRefused, match="origin"):
        definition.decision(
            admission("second-answer-receiver", duplicate_state), duplicate_state
        )


def test_context_refuses_unowned_frames_duplicate_inputs_and_foreign_assignment():
    context_id = ContextId("owner")
    frame = RunInboxFrame(
        message_id=MessageId("input"),
        schema_version=SchemaVersion(1),
        meta=MessageMeta(
            id=MessageId("input"),
            name=parse_message_name("communication.message_posted"),
            at=OccurredAt(1),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
        ),
        payload={},
    )
    inbox = RunInboxState(frames=(frame,), deliveries=())
    record = ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Owner",
        instructions="",
    )

    communication = complete_communication(
        messages=(
            PostedCommunicationMessage(
                message_id=frame.message_id,
                channel_id=ChannelId("channel"),
                sender_endpoint_id=context_endpoint_id("sender"),
                content=TextMessageContent(kind=MessageContentKind.TEXT, text="Input"),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(1),
                origin=None,
            ),
        )
    )
    item = ContextConversationInput(
        message_id=frame.message_id,
        source_context_id=record.context_id,
        source_message_id=frame.message_id,
        channel_id=ChannelId("channel"),
        position=LogPosition(1),
    )
    with pytest.raises(ValueError, match="delivery or durable pending input"):
        ContextState(record=record, inbox=inbox, communication=communication)
    with pytest.raises(ValueError, match="input identities must be unique"):
        ContextState(
            record=record,
            inbox=inbox,
            communication=communication,
            conversation_inputs=(item, item),
        )
    with pytest.raises(ValueError, match="absent Run"):
        ContextState(
            record=record,
            inbox=inbox,
            communication=communication,
            conversation_inputs=(
                item.model_copy(update={"assigned_run_id": RunId("foreign")}),
            ),
        )
    with pytest.raises(ValueError, match="exact canonical Channel message"):
        ContextState(record=record, inbox=inbox, conversation_inputs=(item,))
    accepted = ContextState(
        record=record,
        inbox=inbox,
        communication=communication,
        conversation_inputs=(item,),
    )
    assert accepted.inbox.frames == (frame,)
