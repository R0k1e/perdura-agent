from __future__ import annotations

from helpers.communication_state import (
    channel_with_members,
    context_endpoint,
    merge_communication_states,
    operator_channel_state,
)
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.attention_queries import (
    pending_attention,
    pending_owned_interaction,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
)


def _request_message(
    *,
    channel_id: ChannelId,
    context_id: ContextId,
    run_id: RunId,
    request: ConfirmationRequest | ApprovalRequest,
    message_id: str,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(message_id),
        channel_id=channel_id,
        sender_endpoint_id=context_endpoint_id(context_id),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=context_id,
            run_id=run_id,
            request=request,
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(13.0),
        origin=CommunicationOrigin(
            context_id=context_id,
            run_id=run_id,
            step_id=StepId("step-1"),
        ),
    )


def test_pending_owned_interaction_finds_a_mailbox_confirmation_dashboard_attention_misses() -> (
    None
):
    context_id = ContextId("context-1")
    run_id = RunId("run-1")
    operator = operator_channel_state(str(context_id))
    mailbox_id = ChannelId("requester-session")
    mailbox = channel_with_members(
        mailbox_id,
        "Requester",
        (context_endpoint(str(context_id)),),
    )
    confirmation = ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION,
        title="Confirm booking",
        body="Book the selected room.",
    )
    state = merge_communication_states(operator, mailbox).model_copy(
        update={
            "messages": (
                _request_message(
                    channel_id=mailbox_id,
                    context_id=context_id,
                    run_id=run_id,
                    request=confirmation,
                    message_id="mailbox-confirm",
                ),
            )
        }
    )
    dashboard = dashboard_endpoint_id(str(context_id))

    owned = pending_owned_interaction(state, context_id, run_id)
    assert owned is not None
    assert owned.message_id == MessageId("mailbox-confirm")
    assert owned.channel_id == mailbox_id
    assert pending_attention(state, dashboard, owner=(context_id, run_id)) is None


def test_pending_owned_interaction_still_surfaces_an_approval_for_the_run_wait() -> (
    None
):
    context_id = ContextId("context-1")
    run_id = RunId("run-1")
    operator = operator_channel_state(str(context_id))
    mailbox_id = ChannelId("requester-session")
    mailbox = channel_with_members(
        mailbox_id,
        "Requester",
        (context_endpoint(str(context_id)),),
    )
    approval = ApprovalRequest(
        goal_epoch=0,
        intent=InteractionIntent.APPROVAL,
        title="Context permission required",
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=ContextPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            context_id=ContextId("context-1"),
                        ),
                        level=PermissionLevel.READ,
                    ),
                ),
                reason="Inspect the participating Context",
            ),
        ),
    )
    state = merge_communication_states(operator, mailbox).model_copy(
        update={
            "messages": (
                _request_message(
                    channel_id=mailbox_id,
                    context_id=context_id,
                    run_id=run_id,
                    request=approval,
                    message_id="mailbox-approval",
                ),
            )
        }
    )

    owned = pending_owned_interaction(state, context_id, run_id)
    assert owned is not None
    assert owned.message_id == MessageId("mailbox-approval")
