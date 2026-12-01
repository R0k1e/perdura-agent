"""An ordinary inbound communication item renders its reply route through the
real presentation pipeline.
"""

from __future__ import annotations

from helpers.context_execution import responsible_descriptor
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.visible_handles import ChannelReplyHandle
from perdura.kernel.communication.message_posted_visibility import (
    MESSAGE_POSTED_VISIBILITY,
)
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.transform import (
    CommunicationMessagePresentation,
    CommunicationParentPreview,
)
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from support.rendered_item import render_one_item


def _posted_definition() -> MessageDefinition:
    return MessageDefinition(
        name=MESSAGE_POSTED,
        scope=MessageScope.CONTEXT,
        payload=MessagePosted,
        schema_version=SchemaVersion(1),
        reducer=lambda state, message: state,
    )


def _message(
    *, message_id: str, sender_context_id: str, reply_to: str | None = None
) -> Message:
    sender = context_endpoint_id(sender_context_id)
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=sender
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data=MessagePosted(
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=sender,
            content=TextMessageContent(
                kind=MessageContentKind.TEXT, text="the question"
            ),
            attachments=(),
            origin=None,
        ),
    )


def _authority_binding(context_id: str) -> EndpointAuthorityBinding:
    owner = ContextId(context_id)
    descriptor = responsible_descriptor(owner)
    return EndpointAuthorityBinding(
        endpoint_id=context_endpoint_id(context_id),
        authority=resolve_endpoint_authority(descriptor),
        context_id=owner,
    )


def _context(
    *,
    viewer_context_id: str,
    parent_previews: tuple[CommunicationParentPreview, ...] = (),
    parent_context_id: str | None = None,
) -> AgentViewContext:
    snapshot = ToolDocsSnapshot(handle_specs=(ChannelReplyHandle.contract,))
    return AgentViewContext(
        bounded_parent_previews=parent_previews,
        media_budget=None,
        timezone_policy=TimezonePolicy(),
        tool_docs_snapshot=snapshot,
        endpoint_authorities=(
            _authority_binding("context-1"),
            _authority_binding("context-2"),
        ),
        viewer_endpoint_id=context_endpoint_id(viewer_context_id),
        requester_endpoint_id=(
            context_endpoint_id(parent_context_id)
            if parent_context_id is not None
            else None
        ),
        work_item_goals=(),
    )


def _guide_contribution() -> tuple[tuple[MessageGuideContribution, str], ...]:
    registry = MessageDefinitionRegistry()
    guide_registry = MessageGuideContributionRegistry()
    install_context_message_presentations(
        registry=registry, guide_registry=guide_registry, additional_presentations=()
    )
    return tuple(
        (registered.contribution, registered.owner)
        for registered in guide_registry.resolve(MESSAGE_POSTED)
    )


def test_an_ordinary_inbound_message_still_carries_the_reply_route_guide() -> None:
    """A message from another Context renders its inbound reply guide."""

    text = render_one_item(
        definition=_posted_definition(),
        presentation=MessagePresentation(projector=CommunicationMessagePresentation()),
        visibility=MESSAGE_POSTED_VISIBILITY,
        message=_message(message_id="m1", sender_context_id="context-2"),
        context=_context(viewer_context_id="context-1"),
        guide_contributions=_guide_contribution(),
    )

    assert "# guide" in text


def _rendered_from_context_2(*, parent_context_id: str | None) -> str:
    return render_one_item(
        definition=_posted_definition(),
        presentation=MessagePresentation(projector=CommunicationMessagePresentation()),
        visibility=MESSAGE_POSTED_VISIBILITY,
        message=_message(message_id="m3", sender_context_id="context-2"),
        context=_context(
            viewer_context_id="context-1", parent_context_id=parent_context_id
        ),
        guide_contributions=_guide_contribution(),
    )


_FROM_THE_READER = (
    "# message name=communication.message_posted authority=agent sender=me.context "
    "at=1970-01-01T00:00:01"
)


def test_the_header_of_another_contexts_message_states_the_sending_context() -> None:
    """The header identifies a Context sender, and the guide states its role."""

    as_child = _rendered_from_context_2(parent_context_id="context-2")
    as_other = _rendered_from_context_2(parent_context_id=None)

    assert 'sender="another Agent"' in as_child.splitlines()[1]
    assert 'sender="another Agent"' in as_other.splitlines()[1]
    for text in (as_child, as_other):
        assert "# guide" in text
        assert "context-2" not in text.splitlines()[1]
    assert as_child.splitlines()[2:] == as_other.splitlines()[2:]


_PARENT_REQUEST = (
    "Please check the status of flight CA1234, then use those details to "
    "prepare a booking request for John Doe in economy. After that, get the "
    "weather for Paris and look up the USD to EUR exchange rate."
)


def test_the_self_receipt_carries_no_guide_and_a_bounded_preview() -> None:
    """GTE-RECEIPT-001, GTE-PREVIEW-001: the sender's own receipt is the item
    the Agent reads after it replies. It states what it sent and, in 80
    characters, which message it answered -- and carries no guide, because the
    static instruction states what a receipt is and the sender is never told to
    reply to itself."""

    preview = CommunicationParentPreview(
        parent_message_id=MessageId("parent"), text=_PARENT_REQUEST
    )
    text = render_one_item(
        definition=_posted_definition(),
        presentation=MessagePresentation(projector=CommunicationMessagePresentation()),
        visibility=MESSAGE_POSTED_VISIBILITY,
        message=_message(
            message_id="m2", sender_context_id="context-1", reply_to="parent"
        ),
        context=_context(viewer_context_id="context-1", parent_previews=(preview,)),
        guide_contributions=_guide_contribution(),
    )

    bounded = _PARENT_REQUEST[:79] + "\u2026"
    assert text == (
        "me.mailbox[1][0]\n"
        f"{_FROM_THE_READER}\n"
        'gist = {"content": {"kind": "text", "text": "the question"}, '
        f'"parent_preview": {{"text": "{bounded}"}}}}'
    )
