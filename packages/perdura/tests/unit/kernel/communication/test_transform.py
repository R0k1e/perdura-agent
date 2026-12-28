from __future__ import annotations

import ast
from dataclasses import dataclass
from inspect import signature

import pytest
from helpers.context_execution import responsible_descriptor
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
)
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    email_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ChoiceOption,
    ChooseManyRequest,
    ChooseOneRequest,
    CollectInputRequest,
    CollectSecretRequest,
    ConfirmationRequest,
    InputField,
    InteractionIntent,
    InteractionRequest,
    SecretField,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.visible_handles import ChannelReplyHandle
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.message_sender import communication_item_authority
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContent,
    MessageContentKind,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.transform import (
    AuthorizedCommunicationProjection,
    CommunicationMessagePresentation,
    CommunicationParentPreview,
    DurableCommunicationMessageProjection,
    DurableProjectedAttachment,
    communication_message_guide,
    expand_attachment_paths,
)
from perdura.plugins.builtin.email.tool import EmailMessageHandle
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
)


def _message(
    message_id: str,
    content: MessageContent,
    *,
    reply_to: str | None = None,
    channel_id: str = "channel-1",
    sender_context_id: str = "context-1",
    attachments: tuple[ResourceAttachment, ...] = (),
) -> Message:
    sender = context_endpoint_id(sender_context_id)
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=sender,
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId(channel_id),
            sender_endpoint_id=sender,
            content=content,
            attachments=attachments,
        ),
    )


@dataclass(frozen=True)
class _Resolver:
    preview: CommunicationParentPreview

    def __call__(
        self,
        message: Message,
        payload: MessagePosted,
        context: AgentViewContext,
    ) -> AuthorizedCommunicationProjection:
        del context
        return AuthorizedCommunicationProjection(
            message_id=message.meta.id,
            channel_id=payload.channel_id,
            parent_message_id=message.meta.reply_to,
            parent_preview=self.preview if message.meta.reply_to is not None else None,
            attachments=payload.attachments,
        )


def _transform() -> tuple[CommunicationMessagePresentation, AgentViewContext]:
    preview = CommunicationParentPreview(
        parent_message_id=MessageId("parent"),
        text="parent",
    )
    context = AgentViewContext(
        bounded_parent_previews=(preview,),
    )
    return (
        CommunicationMessagePresentation(context_resolver=_Resolver(preview=preview)),
        context,
    )


def test_each_canonical_message_has_an_independent_visible_identity() -> None:
    transform, context = _transform()
    first = _message(
        "m1",
        TextMessageContent(kind=MessageContentKind.TEXT, text="one"),
    )
    second = _message(
        "m2",
        TextMessageContent(kind=MessageContentKind.TEXT, text="two"),
    )
    reply = _message(
        "m3",
        TextMessageContent(kind=MessageContentKind.TEXT, text="reply"),
        reply_to="parent",
    )
    other_channel = _message(
        "m4",
        TextMessageContent(kind=MessageContentKind.TEXT, text="other"),
        channel_id="channel-2",
    )

    visible = tuple(
        transform(message, context) for message in (first, second, reply, other_channel)
    )

    assert tuple(item.data["content"]["text"] for item in visible) == (
        "one",
        "two",
        "reply",
        "other",
    )


def _reply_route_snapshot() -> ToolDocsSnapshot:
    return ToolDocsSnapshot(handle_specs=(ChannelReplyHandle.contract,))


@pytest.mark.parametrize(
    "interaction_request",
    (
        ApprovalRequest(
            goal_epoch=0,
            intent=InteractionIntent.APPROVAL,
            title="Approval",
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
        ),
        ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION,
            title="Confirmation",
            body="Confirm?",
        ),
        CollectInputRequest(
            intent=InteractionIntent.COLLECT_INPUT,
            title="Input",
            body="Provide input",
            fields=(InputField(key="value", label="Value"),),
        ),
        CollectSecretRequest(
            intent=InteractionIntent.COLLECT_SECRET,
            title="Secret",
            body="Provide secret",
            fields=(SecretField(key="token", label="Token"),),
        ),
        ChooseOneRequest(
            intent=InteractionIntent.CHOOSE_ONE,
            title="One",
            body="Choose one option",
            question="Choose one",
            options=(
                ChoiceOption(value="a", label="A"),
                ChoiceOption(value="b", label="B"),
            ),
        ),
        ChooseManyRequest(
            intent=InteractionIntent.CHOOSE_MANY,
            title="Many",
            body="Choose multiple options",
            question="Choose many",
            options=(
                ChoiceOption(value="a", label="A"),
                ChoiceOption(value="b", label="B"),
            ),
        ),
    ),
)
def test_guide_names_the_reply_route_for_a_non_receipt_interaction_request(
    interaction_request: InteractionRequest,
) -> None:
    """An inbound request carries its reply route in the per-message guide."""

    request = _message(
        "request",
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=ContextId("context-2"),
            run_id=RunId("run-2"),
            request=interaction_request,
        ),
        sender_context_id="context-2",
    )
    guides = communication_message_guide(
        request,
        _viewer_context("context-1", tool_docs_snapshot=_reply_route_snapshot()),
    )

    assert len(guides) == 1


def _context_authorities() -> tuple[EndpointAuthorityBinding, ...]:
    return tuple(
        EndpointAuthorityBinding(
            endpoint_id=context_endpoint_id(context_id),
            authority=resolve_endpoint_authority(responsible_descriptor(context_id)),
            context_id=context_id,
        )
        for context_id in (ContextId("context-1"), ContextId("context-2"))
    )


def _viewer_context(
    viewer_context_id: str | None,
    *,
    tool_docs_snapshot: ToolDocsSnapshot | None = None,
) -> AgentViewContext:
    return AgentViewContext(
        viewer_endpoint_id=(
            context_endpoint_id(viewer_context_id)
            if viewer_context_id is not None
            else None
        ),
        tool_docs_snapshot=tool_docs_snapshot,
        endpoint_authorities=_context_authorities(),
    )


def _posted(message_id: str, *, sender_context_id: str) -> Message:
    return _message(
        message_id,
        TextMessageContent(kind=MessageContentKind.TEXT, text="the report"),
        sender_context_id=sender_context_id,
    )


def test_the_viewing_tasks_own_message_carries_no_guide() -> None:
    """GTE-RECEIPT-001: the sender's own receipt carries no guide at all.

    The item that woke the Task may be its own words coming back. The static
    instruction states the receipt rule once, and the sender is never told to
    reply to itself, so the branch emits nothing -- even with a docs snapshot
    present, so this is the self-receipt branch staying silent deliberately,
    not merely no snapshot to render a line from.
    """

    guides = communication_message_guide(
        _posted("m1", sender_context_id="context-1"),
        _viewer_context("context-1", tool_docs_snapshot=_reply_route_snapshot()),
    )

    assert guides == ()


def test_another_tasks_message_carries_one_guide() -> None:
    """RCPT-002/MBX-003: the discriminator is the endpoint, not the authority.

    Both endpoints resolve to the same `MessageAuthority.AGENT`, so a
    guide keyed on authority would call another Task's message a receipt.
    A message from another Task is an inbound item and carries one guide.
    """

    viewer = responsible_descriptor(ContextId("context-1"))
    sender = responsible_descriptor(ContextId("context-2"))
    assert resolve_endpoint_authority(viewer) == resolve_endpoint_authority(sender)
    assert resolve_endpoint_authority(sender) == MessageAuthority.AGENT

    guides = communication_message_guide(
        _posted("m2", sender_context_id="context-2"),
        _viewer_context("context-1", tool_docs_snapshot=_reply_route_snapshot()),
    )

    assert len(guides) == 1


def test_a_reply_route_does_not_restate_the_sender_role() -> None:
    """The item header owns the sender; both inbound messages can be replied to."""

    message = _posted("m4", sender_context_id="context-2")
    as_child = AgentViewContext(
        viewer_endpoint_id=context_endpoint_id("context-1"),
        requester_endpoint_id=context_endpoint_id("context-2"),
        endpoint_authorities=_context_authorities(),
    )
    as_other = AgentViewContext(
        viewer_endpoint_id=context_endpoint_id("context-1"),
        endpoint_authorities=_context_authorities(),
    )

    (from_parent,) = communication_message_guide(message, as_child)
    (from_other,) = communication_message_guide(message, as_other)

    assert from_parent == from_other
    assert from_parent


def test_user_and_agent_messages_offer_the_same_item_reply_route() -> None:
    """Reply uses the delivered item regardless of the sender's authority."""

    sender = im_session_endpoint_id("dashboard", "default", "context-1")
    from_user = Message(
        meta=MessageMeta(
            id=MessageId("m5"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=sender
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
            attachments=(),
        ),
    )
    context = _viewer_context("context-1", tool_docs_snapshot=_reply_route_snapshot())

    (user_route,) = communication_message_guide(from_user, context)
    (task_route,) = communication_message_guide(
        _posted("m6", sender_context_id="context-2"), context
    )

    assert user_route == task_route
    assert user_route


def test_a_watched_mail_offers_a_call_the_email_message_accepts() -> None:
    sender = email_endpoint_id("sender@example.test")
    mail = Message(
        meta=MessageMeta(
            id=MessageId("mail"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=sender
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="Which day?"),
            attachments=(),
        ),
    )
    (guide,) = communication_message_guide(mail, _viewer_context("context-1"))
    expression = ast.parse(guide.partition("await ")[2].rstrip("."), mode="eval").body
    assert isinstance(expression, ast.Call)
    assert isinstance(expression.func, ast.Attribute)
    method = getattr(EmailMessageHandle, expression.func.attr)
    arguments = signature(method.__call__).bind(
        None,
        *expression.args,
        **{arg.arg: arg.value for arg in expression.keywords if arg.arg},
    )
    assert "body" in arguments.arguments


def test_a_view_naming_no_viewer_endpoint_carries_no_guide() -> None:
    """RCPT-002: a projection serving no Task, such as the glance projection,
    carries no guide -- deliberately not restored to the pre-regression
    channel-route line, since no Task ever reads this projection."""

    guides = communication_message_guide(
        _posted("m3", sender_context_id="context-1"),
        _viewer_context(None, tool_docs_snapshot=_reply_route_snapshot()),
    )

    assert guides == ()


_LONG_PARENT_TEXT = (
    "Please check the status of flight CA1234, then use those details to "
    "prepare a booking request for John Doe in economy. After that, get the "
    "weather for Paris and look up the USD to EUR exchange rate."
)


def _reply_projection(
    *, sender_context_id: str, viewer_context_id: str | None, parent_text: str
) -> DurableCommunicationMessageProjection:
    preview = CommunicationParentPreview(
        parent_message_id=MessageId("parent"), text=parent_text
    )
    context = AgentViewContext(
        bounded_parent_previews=(preview,),
        viewer_endpoint_id=(
            context_endpoint_id(viewer_context_id)
            if viewer_context_id is not None
            else None
        ),
    )
    reply = _message(
        "reply",
        TextMessageContent(kind=MessageContentKind.TEXT, text="answer"),
        reply_to="parent",
        sender_context_id=sender_context_id,
    )
    visible = CommunicationMessagePresentation(
        context_resolver=_Resolver(preview=preview)
    )(reply, context)
    return DurableCommunicationMessageProjection.model_validate(visible.data)


def test_the_parent_preview_of_a_message_the_viewer_sent_is_bounded_to_80_characters() -> (
    None
):
    """GTE-PREVIEW-001: the Agent wrote the reply, so the preview only says which
    message it attached to and its opening words say that."""

    projection = _reply_projection(
        sender_context_id="context-1",
        viewer_context_id="context-1",
        parent_text=_LONG_PARENT_TEXT,
    )

    assert projection.parent_preview is not None
    assert projection.parent_preview.text == _LONG_PARENT_TEXT[:79] + "\u2026"
    assert len(projection.parent_preview.text) == 80


def test_a_parent_preview_no_longer_than_80_characters_is_unchanged_for_the_sender() -> (
    None
):
    projection = _reply_projection(
        sender_context_id="context-1",
        viewer_context_id="context-1",
        parent_text="x" * 80,
    )

    assert projection.parent_preview is not None
    assert projection.parent_preview.text == "x" * 80


def test_project_preserves_reply_identity_channel_preview_and_no_handle() -> None:
    transform, context = _transform()
    parent = _message(
        "parent",
        TextMessageContent(kind=MessageContentKind.TEXT, text="parent"),
    )
    reply = _message(
        "reply",
        TextMessageContent(kind=MessageContentKind.TEXT, text="child"),
        reply_to="parent",
        attachments=(
            ResourceAttachment(
                resource_id=ResourceId("resource-1"),
                name="report.txt",
            ),
        ),
    )
    visible = (transform(parent, context), transform(reply, context))

    reply_projection = DurableCommunicationMessageProjection.model_validate(
        visible[1].data
    )
    assert reply_projection.content.text == "child"
    assert reply_projection.parent_preview is not None
    assert (
        reply_projection.parent_preview.text == context.bounded_parent_previews[0].text
    )
    assert reply_projection.attachments == (
        DurableProjectedAttachment(
            name="report.txt",
            path="attachments/resource-1/report.txt",
        ),
    )
    # The pure Transform never attaches a handle; it is rebuilt at runtime from
    # data when the mailbox is prepared. A projection also carries media, empty
    # here because this Transform emits none.
    assert set(visible[1].model_dump(mode="json")) == {"data", "media"}
    assert visible[1].media == ()


def test_transform_rejects_non_communication_message() -> None:
    transform, _ = _transform()
    message = _message(
        "m1",
        TextMessageContent(kind=MessageContentKind.TEXT, text="one"),
    )
    invalid = message.model_copy(
        update={
            "meta": message.meta.model_copy(
                update={"name": parse_message_name("task.created")}
            )
        }
    )

    with pytest.raises(ValueError, match=r"communication\.message_posted"):
        transform(invalid, AgentViewContext())


def test_a_stored_attachment_suffix_renders_at_the_task_private_root() -> None:
    data = {
        "statements": [{"contributor_id": "declared-inputs", "subjects_not_listed": 0}],
        "attachments": [{"name": "content", "path": "attachments/input-1/content"}],
    }
    expanded = expand_attachment_paths(data, private_root="/recovered")
    assert expanded["attachments"] == [
        {"name": "content", "path": "/recovered/attachments/input-1/content"}
    ]
    assert expanded["statements"] == data["statements"]


def test_an_approval_preview_states_target_and_level_without_routing_fields() -> None:
    transform, _context = _transform()
    request = ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        goal_epoch=0,
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=ContextPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            context_id=ContextId("context-2"),
                        ),
                        level=PermissionLevel.READ,
                    ),
                ),
                reason="Read the selected Agent",
            ),
        ),
    )
    message = _message(
        "approval-preview",
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=ContextId("context-2"),
            run_id=RunId("run-2"),
            request=request,
        ),
    )
    visible = transform(message, _viewer_context("context-2"))
    data = visible.data
    assert isinstance(data, dict)
    content = data["content"]
    assert isinstance(content, dict)
    preview = content["request"]
    assert isinstance(preview, dict)
    assert set(preview) == {"intent", "title", "permissions"}
    permissions = preview["permissions"]
    assert isinstance(permissions, list)
    assert permissions == [
        {"target": "me.context", "level": "read", "reason": "Read the selected Agent"}
    ]
    assert request.permissions[0].requirements[0].object.context_id == "context-2"
    assert (
        communication_item_authority(message, _viewer_context("context-2"))
        is MessageAuthority.RUNTIME
    )
    with pytest.raises(ValueError):
        communication_item_authority(message, AgentViewContext())
