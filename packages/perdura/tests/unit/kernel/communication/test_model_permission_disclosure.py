"""Model approval disclosure leaves canonical Operator authority intact."""

from pathlib import Path

import pytest
from helpers.held_contexts import HeldContext
from helpers.lived_context import open_lived_context
from helpers.message_sends import message_send
from perdura.abi.plugin.channel import (
    AgentChannelInteractionRequestData,
    ChannelInteractionRequestData,
    InteractionRequestLifecycleState,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    ServicePermissionObject,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.channel_views import agent_message_view, message_views
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.delivery.models import (
    DeliveryError,
)
from perdura.kernel.execution.agent_projection import message_preview
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    RunId,
)

_CONTEXT = ContextId("context-model-approval")
_ENDPOINT = "https://model-private.example/v1"
_REFERENCE = "private_model_credential_reference"
_PROVIDER_ARGS = "private_provider_arguments"


def _posted(disclosure: PermissionDisclosureContext) -> PostedCommunicationMessage:
    request = ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title=f"{_ENDPOINT} {_REFERENCE} {_PROVIDER_ARGS}",
        goal_epoch=0,
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=ServicePermissionObject(
                            instance_id=InstanceId("instance"),
                            owner=IMProfileOwner.instance(),
                            service_identity="model-native-definition",
                            endpoint_identity=_ENDPOINT,
                        ),
                        level=PermissionLevel.READ,
                    ),
                ),
                reason=f"{_ENDPOINT} {_REFERENCE} {_PROVIDER_ARGS}",
            ),
        ),
    )
    return PostedCommunicationMessage(
        message_id=MessageId("model-approval"),
        channel_id=operator_channel_id(_CONTEXT),
        sender_endpoint_id=context_endpoint_id(_CONTEXT),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=None,
            request=request,
            permission_disclosure=disclosure,
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1),
        origin=None,
    )


def test_reply_preview_does_not_recover_private_model_card_title() -> None:
    posted = _posted(
        PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
        )
    )
    response = PostedCommunicationMessage(
        message_id=MessageId("model-approval-answer"),
        channel_id=posted.channel_id,
        sender_endpoint_id=posted.sender_endpoint_id,
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.DENY
            ),
        ),
        attachments=(),
        reply_to=posted.message_id,
        occurred_at=OccurredAt(2),
        origin=None,
    )
    context = HeldContext(
        ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        )
    )
    context.write(lambda tx: tx.put(posted, response))
    assert context.ask(lambda rows: message_preview(rows, response)) == (
        "selected-model"
    )


@pytest.mark.parametrize("private", (True, False))
async def test_agent_channel_delivery_error_disclosure_preserves_operator_diagnostics(
    tmp_path: Path, private: bool
) -> None:
    posted = _posted(
        PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
        )
        if private
        else PermissionDisclosureContext()
    )
    context = await open_lived_context(tmp_path / "context.db", context_id=_CONTEXT)
    refused = DeliveryError(
        category=DeliveryErrorCategory.PROVIDER_REJECTION,
        detail=f"provider echoed {_ENDPOINT} {_REFERENCE} {_PROVIDER_ARGS}",
    )
    try:
        await context.store.step(
            lambda tx: tx.put(
                posted,
                message_send(posted.message_id, context_id=_CONTEXT, error=refused),
            )
        )
        (operator,), agent = await context.store.read(
            lambda rows: (
                message_views(rows, (posted,)),
                agent_message_view(rows, posted, private_root=tmp_path),
            )
        )
    finally:
        await context.close()
    assert isinstance(operator.data, ChannelInteractionRequestData)
    assert operator.data.lifecycle.state is (
        InteractionRequestLifecycleState.DELIVERY_FAILED
    )
    assert operator.data.lifecycle.error is not None
    assert _ENDPOINT in operator.data.lifecycle.error.detail
    assert _REFERENCE in operator.data.lifecycle.error.detail
    assert isinstance(agent.data, AgentChannelInteractionRequestData)
    assert agent.data.lifecycle.state == operator.data.lifecycle.state
    assert agent.data.lifecycle.delivery_id == operator.data.lifecycle.delivery_id
    assert agent.data.lifecycle.error is not None
    assert agent.data.lifecycle.error.category == operator.data.lifecycle.error.category
    if private:
        assert _ENDPOINT not in agent.data.lifecycle.error.detail
        assert _REFERENCE not in agent.data.lifecycle.error.detail
        assert _PROVIDER_ARGS not in agent.data.lifecycle.error.detail
    else:
        assert agent.data.lifecycle.error == operator.data.lifecycle.error


def test_private_disclosure_cannot_be_attached_to_a_confirmation() -> None:
    with pytest.raises(ValueError):
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=RunId("run-model"),
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Proceed"
            ),
            permission_disclosure=PermissionDisclosureContext(
                kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
            ),
        )
