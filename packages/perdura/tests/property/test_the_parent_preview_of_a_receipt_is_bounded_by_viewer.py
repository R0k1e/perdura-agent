"""GTE-PREVIEW-001/002: the bound on a parent preview is a function of the viewer.

The Agent wrote its own reply, so the preview of what it answered only has to
identify the parent. Any other viewer, and a projection serving no Context, states
what a reply answers in full.
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import (
    AuthorizedCommunicationProjection,
    CommunicationMessagePresentation,
    CommunicationParentPreview,
    DurableCommunicationMessageProjection,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
)

_SENDER = context_endpoint_id(ContextId("context-1"))
_OTHER = context_endpoint_id(ContextId("context-2"))
_OWN_BOUND = 80


class _Resolver:
    def __init__(self, preview: CommunicationParentPreview) -> None:
        self._preview = preview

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
            parent_preview=self._preview,
            attachments=payload.attachments,
        )


def _preview_text_seen_by(viewer: EndpointId | None, parent_text: str) -> str:
    preview = CommunicationParentPreview(
        parent_message_id=MessageId("parent"), text=parent_text
    )
    reply = Message(
        meta=MessageMeta(
            id=MessageId("reply"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=_SENDER
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId("parent"),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=_SENDER,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="answer"),
            attachments=(),
        ),
    )
    context = AgentViewContext(
        bounded_parent_previews=(preview,),
        viewer_endpoint_id=viewer,
    )
    visible = CommunicationMessagePresentation(context_resolver=_Resolver(preview))(
        reply, context
    )
    projection = DurableCommunicationMessageProjection.model_validate(visible.data)
    assert projection.parent_preview is not None
    return projection.parent_preview.text


_parent_texts = st.text(min_size=1, max_size=512)


@given(parent_text=_parent_texts)
def test_a_preview_of_the_senders_own_reply_never_exceeds_the_bound(
    parent_text: str,
) -> None:
    seen = _preview_text_seen_by(_SENDER, parent_text)

    assert len(seen) <= _OWN_BOUND
    if len(parent_text) <= _OWN_BOUND:
        assert seen == parent_text
    else:
        assert seen == parent_text[: _OWN_BOUND - 1] + "…"


@given(parent_text=_parent_texts, viewer=st.sampled_from((_OTHER, None)))
def test_any_other_viewer_and_a_projection_with_no_viewer_keep_the_full_preview(
    parent_text: str, viewer: EndpointId | None
) -> None:
    assert _preview_text_seen_by(viewer, parent_text) == parent_text
