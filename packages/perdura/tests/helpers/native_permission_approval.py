"""Actual Context approval commands through the native Actor/SQLite writer."""

from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.communication.queries import context_operator_channel
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
)

from helpers.actor_deadline import actor_test_deadline


async def resolve_native_approval(
    opened,
    context_id: ContextId,
    run_id: RunId,
    step_id: StepId,
    *,
    permissions,
    decision: ApprovalDecision,
    request_key: str,
):
    state = await opened.contexts.snapshot(context_id)
    channel = context_operator_channel(state.communication, context_id)
    if channel is None:
        raise ValueError("The actual Context opening must provide its operator Channel")
    request_id = MessageId(f"{request_key}:request")
    grant_ids = tuple(
        MessageId(f"{request_key}:policy:{index}")
        for index, _ in enumerate(permissions)
    )
    await opened.contexts.submit(
        context_id,
        Command(
            command_id=CommandId(f"{request_key}:post"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=channel.definition.channel_id,
                sender_endpoint_id=context_endpoint_id(context_id),
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=context_id,
                    run_id=run_id,
                    request=ApprovalRequest(
                        goal_epoch=state.record.permission_goal_epoch,
                        intent=InteractionIntent.APPROVAL,
                        title="Approve a specific permission",
                        permissions=tuple(permissions),
                        allow_always=True,
                    ),
                ),
                attachments=(),
                message_id=request_id,
                occurred_at=OccurredAt(6),
                reply_to=None,
                origin=CommunicationOrigin(
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                ),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    await opened.contexts.submit(
        context_id,
        Command(
            command_id=CommandId(f"{request_key}:resolve"),
            name=RESOLVE_INTERACTION,
            data=ResolveInteraction(
                context_id=context_id,
                run_id=run_id,
                channel_id=channel.definition.channel_id,
                sender_endpoint_id=dashboard_endpoint_id(context_id),
                request_message_id=request_id,
                response_message_id=MessageId(f"{request_key}:response"),
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=decision,
                ),
                policy_message_ids=grant_ids,
                secret_bindings=(),
                occurred_at=OccurredAt(7),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return await opened.contexts.snapshot(context_id), grant_ids
