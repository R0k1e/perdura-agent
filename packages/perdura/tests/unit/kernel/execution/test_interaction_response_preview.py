"""An answer is previewed by what it answers.

INTERACTION-CARDS: a reply quote, a Channel's last message and an Agent's
parent preview all read ``message_preview_text``; for an interaction response
that is the title of the request it replies to, never its intent name. An
approval nobody titled is previewed by the reasons the Agent gave.
"""

from __future__ import annotations

from helpers.held_contexts import HeldContext
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectInputRequest,
    CollectInputResponse,
    InputAnswer,
    InputField,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.execution.agent_projection import (
    message_preview,
    message_preview_text,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    RunId,
)

_CHANNEL = ChannelId("channel-1")
_TITLE = "Did the bot message arrive?"


def _request() -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId("request"),
        channel_id=_CHANNEL,
        sender_endpoint_id=im_session_endpoint_id("dashboard", "main", "agent"),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            request=CollectInputRequest(
                intent=InteractionIntent.COLLECT_INPUT,
                title=_TITLE,
                body="",
                fields=(InputField(key="answer", label="Answer"),),
            ),
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1.0),
        origin=None,
    )


def _response() -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId("response"),
        channel_id=_CHANNEL,
        sender_endpoint_id=im_session_endpoint_id("dashboard", "main", "user"),
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="answer", value="yes"),),
            ),
        ),
        attachments=(),
        reply_to=MessageId("request"),
        occurred_at=OccurredAt(2.0),
        origin=None,
    )


def _previewed(
    request: PostedCommunicationMessage, answer: PostedCommunicationMessage
) -> str:
    """The preview of an answer, read where its request is a row."""

    context = HeldContext(
        ContextRecord(
            context_id=ContextId("context-1"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        )
    )
    context.write(lambda tx: tx.put(request, answer))
    return context.ask(lambda rows: message_preview(rows, answer))


def test_an_interaction_response_is_previewed_by_its_request_title() -> None:
    request, response = _request(), _response()

    assert _previewed(request, response) == _TITLE


def test_an_untitled_approval_and_its_answer_are_previewed_by_its_reasons() -> None:
    reason = "Confirm whether the training process is still writing logs."
    request = _request().model_copy(
        update={
            "content": InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=ContextId("context-1"),
                run_id=RunId("run-1"),
                request=ApprovalRequest(
                    intent=InteractionIntent.APPROVAL,
                    permissions=(
                        PermissionRequest(
                            requirements=(
                                PermissionRequirement(
                                    object=NetworkEndpointPermissionObject(
                                        instance_id=InstanceId("preview-instance"),
                                        namespace=NetworkNamespace.TASK,
                                        host="example.com",
                                        port=443,
                                    ),
                                    level=PermissionLevel.READ,
                                ),
                            ),
                            reason=reason,
                        ),
                    ),
                    goal_epoch=0,
                ),
            )
        }
    )
    response = _response().model_copy(
        update={
            "content": InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.APPROVE,
                ),
            )
        }
    )
    assert message_preview_text(request) == reason
    assert _previewed(request, response) == reason
