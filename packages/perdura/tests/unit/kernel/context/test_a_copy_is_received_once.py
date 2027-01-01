"""A message another Agent's store holds arrives here once, as an input."""

from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    agent_endpoint,
    code_call,
    code_claim,
)
from helpers.row_commands import commit, refuse
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.communication.message_commands import new_post
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.received_message import (
    RECEIVE_CONTEXT_MESSAGE,
    ReceiveContextMessage,
)
from perdura.kernel.context.received_rows import RECEIVED_COMMANDS
from perdura.kernel.context.rows import INPUT, MEMBERSHIP, MESSAGE
from perdura.kernel.inbox.wake_rows import entry_wakes
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
)

_DEFINITIONS = context_message_registry()
_CHILD = ContextId("context-2")
_SHARED = ChannelId("shared")


def _copy(
    name: str,
    *,
    source: ContextId = _CHILD,
    sender: ContextId = _CHILD,
    members: tuple[EndpointId, ...] = (AGENT, context_endpoint_id(_CHILD)),
    reply_to: str | None = None,
) -> ReceiveContextMessage:
    return ReceiveContextMessage(
        context_id=CONTEXT,
        source_context_id=source,
        message=new_post(
            MessageId(name),
            channel_id=_SHARED,
            sender=context_endpoint_id(sender),
            says=TextMessageContent(kind=MessageContentKind.TEXT, text=name),
            at=OccurredAt(2.0),
            reply_to=None if reply_to is None else MessageId(reply_to),
        ).message,
        channel=ChannelDefinition(channel_id=_SHARED, name=ChannelName("Shared")),
        endpoints=(agent_endpoint(CONTEXT), agent_endpoint(_CHILD)),
        members=members,
        message_id=MessageId(f"received-{name}"),
        occurred_at=OccurredAt(3.0),
        source=SOURCE,
    )


async def test_a_copy_arrives_once_and_answers_the_code_that_waits(tmp_path) -> None:
    # The question lies in the other Agent's store only.
    wait = code_call("a", AWAIT_MESSAGE_REPLY, {"message_id": "question"})
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, code_claim("a"), wait
    )
    for name, reply_to in (("news", None), ("done", "question")):
        assert await commit(
            store,
            RECEIVED_COMMANDS,
            RECEIVE_CONTEXT_MESSAGE,
            _copy(name, reply_to=reply_to),
            command_id=name,
        ) == ("context.message_received",)
    news, done = await store.read(lambda rows: rows.all(INPUT))
    assert (news.message_id, news.source_context_id, news.source_message_id) == (
        "received-news",
        _CHILD,
        "news",
    )
    assert news.claimed_by is None
    assert done.claimed_by == InputClaim(
        kind=InputClaimKind.CODE, consumer_id=str(wait.operation_id)
    )
    assert await store.read(lambda rows: rows.get(MESSAGE, "news")) is not None
    joined = await store.read(lambda rows: rows.where(MEMBERSHIP, "channel", _SHARED))
    assert len(joined) == 2

    again = _copy("news").model_copy(update={"message_id": MessageId("received-twice")})
    for data, match in (
        (again, "was already received"),
        (_copy("own", source=CONTEXT), "already in its canonical owner's store"),
        (
            _copy("aside", members=(context_endpoint_id(_CHILD),)),
            "canonical Channel membership",
        ),
    ):
        await refuse(
            store,
            RECEIVED_COMMANDS,
            RECEIVE_CONTEXT_MESSAGE,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await store.log.close()


async def test_what_the_agent_wrote_itself_comes_back_as_no_input(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await commit(
        store,
        RECEIVED_COMMANDS,
        RECEIVE_CONTEXT_MESSAGE,
        _copy("mine", sender=CONTEXT),
        command_id="mine",
    )

    assert await store.read(lambda rows: rows.get(MESSAGE, "mine")) is not None
    assert await store.read(lambda rows: rows.all(INPUT)) == ()

    # The other Agent's answer to it is an input, although this Agent began the
    # conversation, and wakes the Agent when no code waits for it.
    await commit(
        store,
        RECEIVED_COMMANDS,
        RECEIVE_CONTEXT_MESSAGE,
        _copy("answer", reply_to="mine"),
        command_id="answer",
    )
    (answer,) = await store.read(lambda rows: rows.all(INPUT))
    assert answer.source_message_id == "answer"
    assert await store.read(lambda rows: entry_wakes(rows, answer, _DEFINITIONS))
    await store.log.close()
