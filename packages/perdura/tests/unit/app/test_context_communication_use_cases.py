"""A person reads and writes the Channels of a Context, and follows one as it changes."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.channel_runtime import ChannelRuntime, said
from helpers.context_store import CONTEXT
from helpers.context_stream_reads import ContextStreamReads
from helpers.conversation_rows import AGENT, PERSON, im_endpoint
from helpers.lived_context import LivedContext, open_lived_context
from helpers.long_context_history import LONG_CONTEXT_ID
from helpers.long_context_reads import call_context
from helpers.stored_cards import operator_call
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.channel import (
    ChannelInferenceInboxDeliveryPhase,
    ChannelInferenceInboxDeliveryView,
    ChannelInteractionRequestData,
    ChannelMessageView,
    InteractionRequestLifecycleState,
)
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.app.channel_views import message_views, sender_identity
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.channels.commands import (
    MarkChannelSeenRequest,
    MessageRequest,
)
from perdura.contracts.public.channels.views import ChannelEventKind
from perdura.kernel.communication.channel_commands import RENAME_CHANNEL
from perdura.kernel.communication.channel_records import EndpointProjection
from perdura.kernel.communication.channel_rows import message_row
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.read_cursor_commands import ADVANCE_READ_CURSOR
from perdura.kernel.context.rows import MEMBERSHIP, MESSAGE
from perdura.kernel.messaging.idempotency import derive_ingress_command_id
from perdura.kernel.messaging.message_log import MessageLogClosed
from perdura.kernel.resource.models import ResourceRecord, canonical_resource_locator
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    ResourceId,
)
from pydantic import ValidationError
from returns.result import Failure

pytestmark = pytest.mark.contract_family("runtime.context")

_CHANNEL = operator_channel_id(CONTEXT)
_CARD = InteractionRequestContent(
    kind=MessageContentKind.INTERACTION_REQUEST,
    context_id=CONTEXT,
    run_id=None,
    request=ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION, title="Go on?", body="Go on?"
    ),
)


@asynccontextmanager
async def _opened(
    tmp_path: Path,
) -> AsyncIterator[tuple[LivedContext, ChannelRuntime, ChannelUseCases]]:
    context = await open_lived_context(tmp_path / "context.db")
    runtime = ChannelRuntime(context)
    try:
        yield context, runtime, ChannelUseCases(runtime)
    finally:
        await context.close()


class _EndingReads(ContextStreamReads):
    async def read_after(self, context_id, position, *, limit):
        await self.local.aclose()
        return ()


class _ClosedLogReads(ContextStreamReads):
    async def read_after(self, context_id, position, *, limit):
        raise MessageLogClosed(
            location="SQLiteMessageLog.read_after",
            path=Path("context/domain.db"),
            scope=MessageScope.CONTEXT,
        )


async def _long_stream(runtime: ContextStreamReads):
    return (
        await ChannelUseCases(runtime).open_stream(
            LONG_CONTEXT_ID,
            operator_channel_id(LONG_CONTEXT_ID),
            call_context=call_context(),
        )
    ).unwrap()


@pytest.mark.parametrize("runtime_type", [_EndingReads, _ClosedLogReads])
async def test_channel_stream_ends_normally_when_its_source_closes(runtime_type):
    runtime = runtime_type()
    stream = await _long_stream(runtime)
    try:
        assert [event async for event in stream] == []
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


@pytest.mark.parametrize("error_type", [ContextAccessDenied, RuntimeError])
async def test_channel_stream_propagates_authorization_and_unknown_failures(error_type):
    error = error_type("Source refused")

    class FailingReads(ContextStreamReads):
        async def read_after(self, context_id, position, *, limit):
            raise error

    runtime = FailingReads()
    stream = await _long_stream(runtime)
    try:
        with pytest.raises(error_type) as failure:
            await anext(stream)
        assert failure.value is error
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


async def test_channel_stream_cancellation_propagates_and_closes_subscription():
    waiting = anyio.Event()
    cancelled = anyio.Event()

    class WaitingReads(ContextStreamReads):
        async def read_after(self, context_id, position, *, limit):
            waiting.set()
            return ()

    runtime = WaitingReads()
    stream = await _long_stream(runtime)

    async def consume():
        try:
            await anext(stream)
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            raise

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(consume)
            await waiting.wait()
            tasks.cancel_scope.cancel()
        assert cancelled.is_set()
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


async def test_channel_stream_rechecks_authority_before_reading_changed_history():
    runtime = ContextStreamReads()
    stream = await _long_stream(runtime)
    runtime.denied = True
    try:
        with pytest.raises(ContextAccessDenied):
            await anext(stream)
        assert runtime.history_reads == []
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


@pytest.mark.parametrize(
    "platform,is_operator", [("dashboard", True), ("feishu", False)]
)
def test_sender_operator_role_comes_from_the_typed_transport_not_the_name(
    platform, is_operator
):
    endpoint_id = im_session_endpoint_id(platform, "default", "named-user")
    endpoint = im_endpoint(endpoint_id, platform, "default", "named-user")
    identity = sender_identity(
        endpoint.model_copy(
            update={
                "descriptor": endpoint.descriptor.model_copy(
                    update={"name": "Operator"}
                )
            }
        )
    )
    assert identity.is_operator is is_operator
    assert identity.is_user is True
    assert identity.display_name == "Operator"


async def test_a_message_shows_who_sent_it_by_the_registered_name(tmp_path):
    endpoint_id = im_session_endpoint_id("feishu", "main", "chat-7")
    endpoint = im_endpoint(endpoint_id, "feishu", "main", "chat-7")
    endpoint = endpoint.model_copy(
        update={
            "descriptor": endpoint.descriptor.model_copy(update={"name": "Alice Chen"})
        }
    )
    async with _opened(tmp_path) as (context, _runtime, _channels):
        await context.hears("from the operator")
        await said(context, "from the Agent")

        def arrive(tx):
            tx.put(EndpointProjection(endpoint=endpoint, registered_at=OccurredAt(49)))
            tx.put(
                PostedCommunicationMessage(
                    message_id=MessageId("external"),
                    channel_id=operator_channel_id(CONTEXT),
                    sender_endpoint_id=endpoint_id,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="from outside"
                    ),
                    attachments=(),
                    reply_to=None,
                    occurred_at=OccurredAt(50),
                    origin=None,
                )
            )

        await context.store.step(arrive)
        views = await context.store.read(
            lambda rows: message_views(rows, rows.all(MESSAGE))
        )
    _operator, agent, external = (view.meta.sender_identity for view in views)
    assert external.endpoint_kind == "im"
    assert external.display_name == "Alice Chen"
    assert external.transport_label == "Feishu"
    assert external.avatar_label == "AC"
    assert external.is_user is True
    assert external.context_id == endpoint.descriptor.owner_context_id
    assert str(endpoint_id) not in external.display_name
    assert agent.context_id == CONTEXT
    assert agent.is_user is False


async def test_a_message_names_each_inference_it_was_delivered_to_once(tmp_path):
    pending = ChannelInferenceInboxDeliveryView(
        context_id=CONTEXT,
        inference_id=InferenceAddress("run-0"),
        phase=ChannelInferenceInboxDeliveryPhase.PENDING,
        inference_failed=False,
    )
    async with _opened(tmp_path) as (context, _runtime, _channels):
        await context.hears("first")
        (view,) = await context.store.read(
            lambda rows: message_views(rows, rows.all(MESSAGE))
        )
    with pytest.raises(ValidationError):
        ChannelMessageView.model_validate(
            {**view.model_dump(), "inference_inbox_deliveries": [pending, pending]}
        )
    foreign = pending.model_copy(update={"context_id": ContextId("foreign")})
    assert (
        len(
            ChannelMessageView.model_validate(
                {**view.model_dump(), "inference_inbox_deliveries": [pending, foreign]}
            ).inference_inbox_deliveries
        )
        == 2
    )


@pytest.mark.parametrize(
    ("phase", "receivers", "accepted"),
    [
        ("pending", (), True),
        ("pending", ("claim",), False),
        ("reserved", (), True),
        ("reserved", ("inference",), False),
        ("consumed", (), False),
        ("consumed", ("inference",), True),
        ("consumed", ("claim",), True),
        ("consumed", ("inference", "claim"), False),
    ],
)
def test_a_delivery_names_the_one_receiver_its_phase_requires(
    phase: str, receivers: tuple[str, ...], accepted: bool
):
    fields = {
        "inference": {"read_by_inference_id": "run-1"},
        "claim": {"claimed_by": {"kind": "code", "consumer_id": "operation"}},
    }
    row: dict[str, object] = {
        "context_id": LONG_CONTEXT_ID,
        "inference_id": "run-0",
        "phase": phase,
        "inference_failed": False,
    }
    for receiver in receivers:
        row |= fields[receiver]
    if accepted:
        ChannelInferenceInboxDeliveryView.model_validate(row)
    else:
        with pytest.raises(ValidationError):
            ChannelInferenceInboxDeliveryView.model_validate(row)


async def test_channel_attachment_projects_resource_identity_without_a_filesystem_path(
    tmp_path,
):
    digest = ResourceDigest("a" * 64)
    async with _opened(tmp_path) as (context, _runtime, _channels):
        await context.store.step(
            lambda tx: tx.put(
                ResourceRecord(
                    resource_id=ResourceId("report"),
                    digest=digest,
                    size=7,
                    media_type=MediaType("text/plain"),
                    locator=canonical_resource_locator(digest),
                )
            )
        )
        await said(
            context,
            "Here it is",
            attachments=(
                ResourceAttachment(resource_id=ResourceId("report"), name="report.txt"),
            ),
        )
        (view,) = await context.store.read(
            lambda rows: message_views(rows, rows.all(MESSAGE))
        )
    assert [item.model_dump(mode="json") for item in view.attachments] == [
        {"resource_id": "report", "name": "report.txt", "media_type": "text/plain"}
    ]


async def test_channel_queries_and_mutations_ask_rows_and_leave_canonical_receipts(
    tmp_path,
):
    async with _opened(tmp_path) as (context, _runtime, service):
        channels = (
            await service.list_channels(CONTEXT, call_context=call_context())
        ).unwrap()
        assert [channel.channel_id for channel in channels] == [_CHANNEL]
        first = (
            await service.send_message(
                CONTEXT,
                _CHANNEL,
                MessageRequest(message="hello"),
                call_context=operator_call("send"),
            )
        ).unwrap()
        reply = (
            await service.send_message(
                CONTEXT,
                _CHANNEL,
                MessageRequest(
                    message="reply body", reply_to_message_id=first.message_id
                ),
                call_context=operator_call("reply"),
            )
        ).unwrap()
        renamed = (
            await service.rename_channel(
                CONTEXT, _CHANNEL, "Operations", call_context=operator_call("rename")
            )
        ).unwrap()
        assert renamed.name == "Operations"
        seen = (
            await service.mark_channel_seen(
                CONTEXT,
                _CHANNEL,
                MarkChannelSeenRequest(through_message_id=reply.message_id),
                call_context=operator_call("seen"),
            )
        ).unwrap()
        assert seen.last_seen_info_message_id == reply.message_id
        page = (
            await service.list_messages(CONTEXT, _CHANNEL, call_context=call_context())
        ).unwrap()
        response, question = page.messages
        assert response.message_id == reply.message_id
        assert response.meta.reply_parent.message_id == first.message_id
        assert response.meta.reply_parent.preview == "hello"
        assert response.meta.sender_identity.context_id == CONTEXT
        assert response.meta.sender_identity.is_user
        assert question.meta.reply_summary.reply_count == 1
        for key, name in (
            ("send", POST_MESSAGE),
            ("reply", POST_MESSAGE),
            ("rename", RENAME_CHANNEL),
            ("seen", ADVANCE_READ_CURSOR),
        ):
            receipt = await context.read_command_receipt(
                CONTEXT,
                derive_ingress_command_id(operator_call(key).idempotency_key, name),
            )
            assert receipt is not None


async def test_a_channel_counts_what_the_person_did_not_read_and_did_not_write(
    tmp_path,
):
    async def shown():
        (channel,) = (
            await service.list_channels(CONTEXT, call_context=call_context())
        ).unwrap()
        return channel

    async with _opened(tmp_path) as (context, _runtime, service):
        empty = await shown()
        assert (empty.message_count, empty.unread_count, empty.last_message) == (
            0,
            0,
            None,
        )

        await context.hears("mine")
        await said(context, "one")
        await said(context, "card", content=_CARD)
        await said(context, "two")
        channel = await shown()
        assert channel.message_count == 4
        assert (channel.unread_count, channel.first_unread_message_id) == (2, "one")
        assert channel.pending_request_count == 1
        assert channel.last_message.preview == "two"
        assert channel.last_message.sender_display_name
        assert channel.is_default
        assert not channel.has_active_run

        await service.mark_channel_seen(
            CONTEXT,
            _CHANNEL,
            MarkChannelSeenRequest(through_message_id=MessageId("one")),
            call_context=operator_call("seen"),
        )
        running = await context.answers(MessageId("mine"))
        channel = await shown()
        assert (channel.unread_count, channel.first_unread_message_id) == (1, "two")
        assert channel.has_active_run

        await context.concludes(running)
        await context.closes()
        # Nobody can answer a card of a closed Context.
        assert (await shown()).pending_request_count == 0


async def test_a_card_reads_answered_and_its_answer_is_named_by_the_question(tmp_path):
    async def states() -> list[object]:
        page = (
            await service.list_messages(CONTEXT, _CHANNEL, call_context=call_context())
        ).unwrap()
        return [
            message.data.lifecycle.state
            for message in page.messages
            if isinstance(message.data, ChannelInteractionRequestData)
        ]

    async with _opened(tmp_path) as (context, _runtime, service):
        await said(context, "card", content=_CARD)
        assert await states() == [InteractionRequestLifecycleState.AWAITING_RESPONSE]

        await context.store.step(
            lambda tx: tx.put(
                message_row(tx, MessageId("card")).model_copy(
                    update={
                        "message_id": MessageId("answer"),
                        "sender_endpoint_id": PERSON,
                        "reply_to": MessageId("card"),
                        "content": InteractionResponseContent(
                            kind=MessageContentKind.INTERACTION_RESPONSE,
                            response=ConfirmationResponse(
                                intent=InteractionIntent.CONFIRMATION, confirmed=True
                            ),
                        ),
                    }
                )
            )
        )
        assert await states() == [InteractionRequestLifecycleState.ANSWERED]
        (channel,) = (
            await service.list_channels(CONTEXT, call_context=call_context())
        ).unwrap()
        assert channel.last_message.preview == "Go on?"


async def test_a_channel_is_paged_by_message_sender_and_kind(tmp_path):
    async def page(**asked):
        return (
            await service.list_messages(
                CONTEXT, _CHANNEL, call_context=call_context(), **asked
            )
        ).unwrap()

    async with _opened(tmp_path) as (context, _runtime, service):
        for number in range(6):
            await context.hears(f"mine {number}")
            await said(context, f"theirs {number}")
        await said(context, "card", content=_CARD)

        found, cursor = [], None
        while True:
            part = await page(limit=5, cursor=cursor)
            found += [message.message_id for message in part.messages]
            cursor = part.next_cursor
            assert part.has_more is (cursor is not None)
            if cursor is None:
                break
        assert found == ["card"] + [
            name
            for number in range(5, -1, -1)
            for name in (f"theirs {number}", f"mine {number}")
        ]

        mine = await page(limit=2, sender=PERSON)
        assert [message.message_id for message in mine.messages] == ["mine 5", "mine 4"]
        assert mine.next_cursor == "mine 4"
        texts = await page(limit=2, sender=AGENT, kind="text")
        assert [item.message_id for item in texts.messages] == ["theirs 5", "theirs 4"]
        cards = await page(limit=1, kind="interaction_request")
        assert [item.message_id for item in cards.messages] == ["card"]
        assert not cards.has_more

        refused = await service.list_messages(
            CONTEXT,
            _CHANNEL,
            cursor=MessageId("nowhere"),
            call_context=call_context(),
        )
        assert isinstance(refused, Failure)


async def test_a_thread_is_the_same_from_any_of_its_messages(tmp_path):
    async def thread(anchor: str, **asked):
        return (
            await service.get_reply_thread(
                CONTEXT,
                _CHANNEL,
                anchor=MessageId(anchor),
                call_context=call_context(),
                **asked,
            )
        ).unwrap()

    async with _opened(tmp_path) as (context, _runtime, service):
        await context.hears("root")
        await said(context, "answer", reply_to="root")
        await said(context, "beside")
        await said(context, "deeper", reply_to="answer")
        await said(context, "second", reply_to="root")

        for anchor in ("root", "answer", "deeper"):
            page = await thread(anchor)
            assert page.root.message_id == "root"
            assert page.root.meta.reply_summary.reply_count == 3
            assert [reply.message_id for reply in page.replies] == [
                "answer",
                "deeper",
                "second",
            ]
            assert not page.has_more
        part = await thread("root", limit=2)
        assert (part.has_more, part.next_cursor) == (True, "deeper")
        rest = await thread("root", limit=2, cursor=part.next_cursor)
        assert [reply.message_id for reply in rest.replies] == ["second"]
        assert (await thread("beside")).root.meta.reply_summary is None


@pytest.mark.parametrize("operation", ["send", "rename"])
async def test_closed_context_history_remains_readable_but_mutations_refuse(
    tmp_path, operation
):
    async with _opened(tmp_path) as (context, _runtime, service):
        await context.hears("Retained")
        await context.closes()
        before = await context.store.everything()
        page = (
            await service.list_messages(CONTEXT, _CHANNEL, call_context=call_context())
        ).unwrap()
        assert page.messages[0].message_id == "Retained"
        if operation == "send":
            result = await service.send_message(
                CONTEXT,
                _CHANNEL,
                MessageRequest(message="Refused"),
                call_context=operator_call("denied"),
            )
        else:
            result = await service.rename_channel(
                CONTEXT, _CHANNEL, "Refused", call_context=operator_call("denied")
            )
        assert isinstance(result, Failure)
        assert result.failure().kind.value == "forbidden"
        assert await context.store.everything() == before


async def test_a_closed_context_admits_the_readers_cursor_advance(tmp_path):
    async with _opened(tmp_path) as (context, _runtime, service):
        await context.hears("Retained")
        await context.closes()
        before = await context.store.everything()
        seen = (
            await service.mark_channel_seen(
                CONTEXT,
                _CHANNEL,
                MarkChannelSeenRequest(through_message_id=MessageId("Retained")),
                call_context=operator_call("read-after-close"),
            )
        ).unwrap()
        assert seen.last_seen_info_message_id == "Retained"
        after = await context.store.everything()
        assert after.pop("read_cursor")
        assert after == before


async def test_only_a_member_reads_a_channel(tmp_path):
    async with _opened(tmp_path) as (context, _runtime, service):
        await context.hears("Private")
        await context.store.step(
            lambda tx: tx.delete(tx.get(MEMBERSHIP, str(_CHANNEL), str(PERSON)))
        )
        result = await service.list_messages(
            CONTEXT, _CHANNEL, call_context=call_context()
        )
        assert isinstance(result, Failure)
        assert result.failure().kind.value == "forbidden"
        listed = await service.list_channels(CONTEXT, call_context=call_context())
        assert listed.unwrap() == []


async def test_a_channel_stream_resumes_inside_one_change(tmp_path):
    async def events(after):
        stream = (
            await ChannelUseCases(ChannelRuntime(context)).open_stream(
                CONTEXT, _CHANNEL, after_cursor=after, call_context=call_context()
            )
        ).unwrap()
        return [event async for event in stream]

    async with _opened(tmp_path) as (context, _runtime, _service):
        first = await context.hears("first")
        start = await context.store.read(lambda rows: rows.position)
        beginning = encode_message_log_cursor(
            start, context_id=CONTEXT, channel_id=_CHANNEL
        )
        await said(context, "answer", reply_to="first")
        await context.answers(first)

        seen = await events(beginning)
        assert [(event.kind, event.data.message_id) for event in seen] == [
            (ChannelEventKind.MESSAGE, "answer"),
            (ChannelEventKind.MESSAGE_UPDATED, "first"),
            (ChannelEventKind.MESSAGE_UPDATED, "first"),
        ]
        assert seen[1].data.meta.reply_summary.reply_count == 1
        assert [
            delivery.phase for delivery in seen[2].data.inference_inbox_deliveries
        ] == [ChannelInferenceInboxDeliveryPhase.CONSUMED]
        # One fact changed two Messages: a reader that got one gets the other.
        assert await events(seen[0].cursor) == seen[1:]
        assert await events(seen[2].cursor) == []
