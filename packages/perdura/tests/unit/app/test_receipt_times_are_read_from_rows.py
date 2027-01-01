"""A receipt counts deliveries, answers and results from a Context's rows."""

from pathlib import Path

from helpers.context_store import CONTEXT, open_context_store
from helpers.work_rows import delivered, resource
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_intent import InteractionIntent
from perdura.abi.plugin.interaction_protocol import CollectInputResponse, InputAnswer
from perdura.abi.result_reference import ResultVersionRef
from perdura.app.receipt_times import exchange_times, result_times
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    EndpointProjection,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    EndpointKind,
    ImEndpointDescriptor,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.work.publications import (
    PublishedResult,
    StoredResultVersion,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    WorkItemId,
)

AGENT, READER = context_endpoint_id(CONTEXT), dashboard_endpoint_id(CONTEXT)
PARENT = context_endpoint_id("parent")
SHOWN, HIDDEN = ChannelId("shown"), ChannelId("hidden")


def _agent(context: str) -> EndpointProjection:
    return EndpointProjection(
        endpoint=CommunicationEndpoint(
            endpoint_id=context_endpoint_id(context),
            descriptor=ContextEndpointDescriptor(
                kind=EndpointKind.CONTEXT,
                context_id=ContextId(context),
                display_name=context,
                role="Agent",
                driver=LlmDriverSpec(description="Agent"),
            ),
        ),
        registered_at=OccurredAt(0),
    )


def _reader() -> EndpointProjection:
    return EndpointProjection(
        endpoint=CommunicationEndpoint(
            endpoint_id=READER,
            descriptor=ImEndpointDescriptor(
                kind=EndpointKind.IM,
                platform="dashboard",
                connection="default",
                session=str(CONTEXT),
                name="Reader",
                owner_context_id=CONTEXT,
                profile_id=None,
                profile_owner=None,
            ),
        ),
        registered_at=OccurredAt(0),
    )


def _message(
    at: float,
    sender: EndpointId,
    content: TextMessageContent | InteractionResponseContent,
    channel: ChannelId = SHOWN,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(f"message-{at}"),
        channel_id=channel,
        sender_endpoint_id=sender,
        content=content,
        attachments=(),
        reply_to=MessageId("card"),
        occurred_at=OccurredAt(at),
        origin=None,
    )


def _answer(*, by_policy: bool) -> InteractionResponseContent:
    return InteractionResponseContent(
        kind=MessageContentKind.INTERACTION_RESPONSE,
        response=CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(InputAnswer(field_key="answer", value="yes"),),
        ),
        answered_by_policy=by_policy,
    )


async def test_the_reader_was_sent_what_its_agent_wrote_and_answered_by_hand(
    tmp_path: Path,
) -> None:
    text = TextMessageContent(kind=MessageContentKind.TEXT, text="hello")
    store = await open_context_store(
        tmp_path / "context.db",
        _agent(str(CONTEXT)),
        _agent("parent"),
        _reader(),
        *(
            ChannelMembership(channel_id=SHOWN, endpoint_id=member)
            for member in (AGENT, READER, PARENT)
        ),
        ChannelMembership(channel_id=HIDDEN, endpoint_id=AGENT),
        _message(1, AGENT, text),
        # Neither another Agent's words, the reader's own, nor a Channel the
        # reader is not in is something it was sent.
        _message(2, PARENT, text),
        _message(3, READER, text),
        _message(4, AGENT, text, HIDDEN),
        _message(5, READER, _answer(by_policy=False)),
        _message(6, READER, _answer(by_policy=True)),
        _message(7, AGENT, _answer(by_policy=False)),
    )
    try:
        assert await store.read(exchange_times) == ((1,), (5,))
    finally:
        await store.log.close()


async def test_every_version_of_a_result_has_its_time(tmp_path: Path) -> None:
    def version(number: int, at: float) -> StoredResultVersion:
        return StoredResultVersion(
            seq=number,
            version=PublishedResult(
                ref=ResultVersionRef(
                    context_id=CONTEXT,
                    result_id=MessageId("report"),
                    version_id=MessageId(f"report-{number}"),
                    version=number,
                    name="report.md",
                ),
                file=delivered("report.md", resource("report", body="done")),
                occurred_at=OccurredAt(at),
                run_id=None,
                work_item_id=WorkItemId("item"),
            ),
        )

    store = await open_context_store(
        tmp_path / "context.db", version(1, 30.5), version(2, 20)
    )
    try:
        assert await store.read(result_times) == (20, 30.5)
    finally:
        await store.log.close()
