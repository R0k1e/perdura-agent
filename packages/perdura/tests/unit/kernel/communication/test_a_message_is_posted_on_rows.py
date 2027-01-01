"""A posted Message reaches its readers, its recipients and the code that waits."""

from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CHAT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    channel_rows,
    code_call,
    code_claim,
    endpoint_row,
    im_endpoint,
    post,
)
from helpers.row_commands import commit, refuse
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.plugin.endpoint import ImportedSpeakerRole
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.communication.channel_commands import (
    RENAME_CHANNEL,
    RenameChannel,
)
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.channel_rows import CHANNEL_COMMANDS
from perdura.kernel.communication.history_import_commands import (
    IMPORT_CHANNEL_HISTORY,
    ImportChannelHistory,
    ImportedHistoryMessage,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import ChannelName, MessageAddressing
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import (
    INPUT,
    MESSAGE,
    WORK_ITEM,
)
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkWait,
    WorkWaitKind,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import hash_command_fingerprint
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import BaseModel, JsonValue

_TEAM = ChannelId("team")


async def test_a_persons_message_is_an_input_and_the_agents_own_is_not(
    tmp_path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    # The Dashboard is a recipient of what the Agent writes, not of its own post.
    for sender, name in ((PERSON, "hello"), (AGENT, "answer")):
        facts = await commit(
            store,
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post(name, sender=sender),
            command_id=name,
        )
        assert facts[0] == "communication.message_posted"
    ambient = post("aside", addressing=MessageAddressing.AMBIENT)
    await commit(store, MESSAGE_COMMANDS, POST_MESSAGE, ambient, command_id="aside")

    inputs = await store.read(lambda rows: rows.all(INPUT))
    assert [(row.source_message_id, row.channel_id) for row in inputs] == [
        ("hello", CONVERSATION)
    ]
    shown = await store.read(read_sections)
    assert [entry.text for entry in shown.tail] == [
        "hello from the person:\nhello",
        "answer from you:\nanswer",
        "aside from the person:\naside",
    ]
    for data, error, match in (
        (post("hello"), CommunicationTransitionError, "duplicate Message identity"),
        (
            post("lost", reply_to="absent"),
            CommunicationTransitionError,
            "reply parent or cursor target does not exist",
        ),
        (
            post("moved", expected_members=(PERSON,)),
            ContextCommandRefused,
            "Prepared Channel membership changed",
        ),
    ):
        await refuse(
            store, MESSAGE_COMMANDS, POST_MESSAGE, data, error=error, match=match
        )

    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    await refuse(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("late"),
        error=ContextCommandRefused,
        match="Context does not admit new communication",
    )
    await store.log.close()


async def test_a_message_goes_to_each_person_outside_once(tmp_path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        endpoint_row(im_endpoint(CHAT, "slack", "team", "room")),
        *channel_rows(_TEAM, AGENT, CHAT),
    )
    assert await commit(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("news", sender=AGENT, channel_id=_TEAM),
        command_id="news",
    ) == ("communication.message_posted", "syscall.requested")
    held = await store.everything()
    # Code never sends to an outside chat whose account nobody checked.
    await refuse(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("unchecked", sender=AGENT, channel_id=_TEAM, code_run_id="run-a"),
        error=PermissionError,
        match="requires its checked account",
    )
    assert await store.everything() == held
    await store.log.close()


async def test_a_reply_reaches_waiting_code_and_ends_a_work_wait(tmp_path) -> None:
    wait = code_call("a", AWAIT_MESSAGE_REPLY, {"message_id": "question"})
    item = WorkItemRecord(
        work_item_id=WorkItemId("work-1"),
        context_id=CONTEXT,
        goal="Ask the person",
        waiting_for=WorkWait(kind=WorkWaitKind.MESSAGE, target_id="question"),
    )
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, code_claim("a"), wait, item
    )

    async def say(name: str, **fields) -> None:
        await commit(
            store,
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post(name, **fields),
            command_id=name,
        )

    async def waits_for() -> WorkWait | None:
        held = await store.read(lambda rows: rows.get(WORK_ITEM, "work-1"))
        assert held is not None
        return held.waiting_for

    await say("question", sender=AGENT)
    await say("reminder", sender=AGENT, reply_to="question")
    assert await waits_for() == item.waiting_for
    await say("other")
    await say("yes", reply_to="question")
    assert await waits_for() is None
    claims = await store.read(
        lambda rows: {row.message_id: row.claimed_by for row in rows.all(INPUT)}
    )
    assert claims == {
        "other": None,
        "yes": InputClaim(kind=InputClaimKind.CODE, consumer_id=str(wait.operation_id)),
    }
    await store.log.close()


def _history(channel: ChannelId = CONVERSATION) -> ImportChannelHistory:
    return ImportChannelHistory(
        channel_id=channel,
        source="notes",
        conversation="first",
        messages=(
            ImportedHistoryMessage(role=ImportedSpeakerRole.USER, content="Hi"),
            ImportedHistoryMessage(role=ImportedSpeakerRole.ASSISTANT, content="Yes"),
        ),
        fact_message_ids=tuple(MessageId(f"imported-{n}") for n in range(6)),
        occurred_at=OccurredAt(2.0),
    )


async def test_an_imported_transcript_asks_nobody_to_act(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await refuse(
        store,
        MESSAGE_COMMANDS,
        IMPORT_CHANNEL_HISTORY,
        _history(ChannelId("absent")),
        error=CommunicationTransitionError,
        match="channel does not exist",
    )
    assert await commit(
        store, MESSAGE_COMMANDS, IMPORT_CHANNEL_HISTORY, _history(), command_id="import"
    ) == (
        *("communication.endpoint_registered",) * 2,
        *("communication.member_added",) * 2,
        *("communication.message_posted",) * 2,
    )
    posted = await store.read(lambda rows: rows.all(MESSAGE))
    assert [(row.message_id, row.addressing) for row in posted] == [
        ("imported-4", MessageAddressing.AMBIENT),
        ("imported-5", MessageAddressing.AMBIENT),
    ]
    assert not await store.read(lambda rows: rows.all(INPUT))
    await store.log.close()


def _released_form(data: BaseModel) -> dict[str, JsonValue]:
    """The Command as v0.1.4 dumped it: a post stated its Message's own fields.

    It also stated a cause and a receiving Run, and both were always empty.
    """

    dumped = data.model_dump(mode="json")
    empty: dict[str, JsonValue] = {"caused_by": None, "receiving_run_id": None}
    return {**empty, **dumped.pop("message", {}), **dumped}


def test_a_stored_retry_still_names_the_same_command() -> None:
    commands = {**CHANNEL_COMMANDS, **MESSAGE_COMMANDS}
    at = OccurredAt(2.0)
    rename = RenameChannel(
        channel_id=_TEAM,
        name=ChannelName("Crew"),
        message_id=MessageId("renamed"),
        occurred_at=at,
    )
    cursor = AdvanceChannelReadCursor(
        channel_id=_TEAM,
        reader_endpoint_id=PERSON,
        through_message_id=MessageId("hello"),
        message_id=MessageId("read"),
        occurred_at=at,
    )
    # The content v0.1.4 hashed for each, which its stored receipts carry.
    for name, data, identifying in (
        (RENAME_CHANNEL, rename, {"channel_id", "name"}),
        (
            ADVANCE_READ_CURSOR,
            cursor,
            {"channel_id", "reader_endpoint_id", "through_message_id"},
        ),
        (
            POST_MESSAGE,
            post("hello"),
            {
                "channel_id",
                "sender_endpoint_id",
                "content",
                "attachments",
                "reply_to",
                "origin",
                "delivery_targets",
                "caused_by",
                "addressing",
                "alert",
                "receiving_run_id",
                "expected_members",
            },
        ),
        (
            IMPORT_CHANNEL_HISTORY,
            _history(),
            {"channel_id", "source", "conversation", "messages"},
        ),
    ):
        assert commands[name].fingerprint(
            Command(command_id=CommandId("retry"), name=name, data=data)
        ) == hash_command_fingerprint(
            name=name,
            content={
                key: value
                for key, value in _released_form(data).items()
                if key in identifying
            },
        )
