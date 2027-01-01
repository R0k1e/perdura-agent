"""What a person and a gateway read of one conversation of a stored Context."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.kernel.communication.channel_reads import ChannelSlice, channel_messages
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.channel_rows import operator_channel_id
from perdura.kernel.communication.message_rows import POST_MESSAGE, response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import MessageId

pytestmark = pytest.mark.anyio


@pytest.fixture
async def held(tmp_path: Path) -> AsyncIterator[LivedContext]:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        yield context
    finally:
        await context.close()


async def _page(
    held: LivedContext, *, limit: int, cursor: MessageId | None = None
) -> ChannelSlice:
    channel_id = operator_channel_id(held.store.context_id)
    return await held.store.read(
        lambda rows: channel_messages(rows, channel_id, limit=limit, cursor=cursor)
    )


async def test_im_history_is_queryable_newest_first_with_message_cursor(
    held: LivedContext,
) -> None:
    for text in ("message-1", "message-2", "message-3"):
        await held.hears(text)

    first = await _page(held, limit=2)
    second = await _page(held, limit=2, cursor=first.next_cursor)

    assert tuple(item.message_id for item in first.messages) == (
        MessageId("message-3"),
        MessageId("message-2"),
    )
    assert first.has_more is True
    assert tuple(item.message_id for item in second.messages) == (
        MessageId("message-1"),
    )
    assert second.has_more is False


async def test_im_reconnect_reads_history_without_duplicate_message_identity(
    held: LivedContext,
) -> None:
    await held.hears("message-1")
    await held.hears("message-2")

    page = await _page(held, limit=20)

    assert tuple(item.message_id for item in page.messages) == (
        MessageId("message-2"),
        MessageId("message-1"),
    )
    assert len({item.message_id for item in page.messages}) == len(page.messages)


async def test_im_message_keeps_its_sender(held: LivedContext) -> None:
    await held.hears("message-1")

    (message,) = (await _page(held, limit=20)).messages

    assert message.sender_endpoint_id == dashboard_endpoint_id(held.store.context_id)


async def test_im_interaction_response_correlates_only_to_request_message(
    held: LivedContext,
) -> None:
    context_id = held.store.context_id
    channel_id = operator_channel_id(context_id)
    await held.happens(
        POST_MESSAGE,
        post(
            "request-1",
            sender=context_endpoint_id(context_id),
            channel_id=channel_id,
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=held.store.context_id,
                run_id=None,
                request=ApprovalRequest(
                    goal_epoch=0,
                    intent=InteractionIntent.APPROVAL,
                    title="Confirm",
                    permissions=(
                        PermissionRequest(
                            requirements=(
                                PermissionRequirement(
                                    object=FilesystemPermissionObject(
                                        instance_id=LOCAL_INSTANCE_ID,
                                        namespace=FilesystemNamespace.HOST,
                                        owner_context_id=None,
                                        path="/fixture/report",
                                    ),
                                    level=PermissionLevel.READ,
                                ),
                            ),
                            reason="test approval",
                        ),
                    ),
                ),
            ),
        ),
    )
    await held.happens(
        POST_MESSAGE,
        post(
            "response-1",
            sender=dashboard_endpoint_id(context_id),
            channel_id=channel_id,
            reply_to="request-1",
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.APPROVE,
                ),
            ),
        ),
    )

    answered = await held.store.read(
        lambda rows: response_to(rows, MessageId("request-1"))
    )
    assert answered is not None
    assert answered.message_id == MessageId("response-1")
    assert (
        await held.store.read(lambda rows: response_to(rows, MessageId("response-1")))
        is None
    )


async def test_im_duplicate_message_identity_is_rejected_during_reconnect(
    held: LivedContext,
) -> None:
    await held.hears("message-1")

    with pytest.raises(
        CommunicationTransitionError, match="duplicate Message identity"
    ):
        await held.hears("message-1")
