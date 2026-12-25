"""Endpoints, Channels, members and read cursors change through their Commands."""

from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CHAT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    agent_endpoint,
    channel_rows,
    im_endpoint,
    post,
)
from helpers.row_commands import commit, refuse
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CLOSE_CHANNEL,
    CREATE_CHANNEL,
    REMOVE_MEMBER,
    RENAME_CHANNEL,
    AddChannelMember,
    CloseChannel,
    CreateChannel,
    RemoveChannelMember,
    RenameChannel,
)
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.channel_rows import (
    CHANNEL_COMMANDS,
    open_own_channels,
)
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    REMOVE_ENDPOINT,
    RegisterEndpoint,
    RemoveEndpoint,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.messages import (
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    ContextEndpointDescriptor,
)
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
)
from perdura.kernel.context.commands import ContextCommandRefused, OpenContext
from perdura.kernel.context.rows import CHANNEL, ENDPOINT, MEMBERSHIP, READ_CURSOR
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.row_commands import row_command
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)

_TEAM = ChannelId("team")
_AT = OccurredAt(2.0)


async def test_an_endpoint_is_registered_once_and_leaves_its_channels(tmp_path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, *channel_rows(_TEAM, AGENT)
    )
    register = RegisterEndpoint(
        endpoint=im_endpoint(CHAT, "slack", "team", "room"),
        message_id=MessageId("registered"),
        occurred_at=_AT,
    )
    assert await commit(
        store, CHANNEL_COMMANDS, REGISTER_ENDPOINT, register, command_id="register"
    ) == ("communication.endpoint_registered",)
    await refuse(
        store,
        CHANNEL_COMMANDS,
        REGISTER_ENDPOINT,
        register,
        error=CommunicationTransitionError,
        match="duplicate endpoint registration",
    )
    for number, channel in enumerate((_TEAM, CONVERSATION)):
        await commit(
            store,
            CHANNEL_COMMANDS,
            ADD_MEMBER,
            AddChannelMember(
                channel_id=channel,
                endpoint_id=CHAT,
                message_id=MessageId(f"joined-{number}"),
                occurred_at=_AT,
            ),
            command_id=f"join-{number}",
        )

    def remove(*members: str) -> RemoveEndpoint:
        return RemoveEndpoint(
            endpoint_id=CHAT,
            message_id=MessageId("gone"),
            membership_message_ids=tuple(MessageId(item) for item in members),
            occurred_at=_AT,
        )

    await refuse(
        store,
        CHANNEL_COMMANDS,
        REMOVE_ENDPOINT,
        remove("left-1"),
        error=ContextCommandRefused,
        match="expected one unique MessageId per membership removal",
    )
    assert await commit(
        store,
        CHANNEL_COMMANDS,
        REMOVE_ENDPOINT,
        remove("left-1", "left-2"),
        command_id="remove",
    ) == (
        "communication.member_removed",
        "communication.member_removed",
        "communication.endpoint_removed",
    )
    assert await store.read(lambda rows: rows.get(ENDPOINT, str(CHAT))) is None
    left = await store.read(lambda rows: rows.all(MEMBERSHIP))
    assert {(row.channel_id, row.endpoint_id) for row in left} == {
        (CONVERSATION, AGENT),
        (CONVERSATION, PERSON),
        (_TEAM, AGENT),
    }
    await refuse(
        store,
        CHANNEL_COMMANDS,
        REMOVE_ENDPOINT,
        remove(),
        error=CommunicationTransitionError,
        match="endpoint does not exist",
    )
    await store.log.close()


async def test_a_closed_channel_keeps_its_row_and_loses_its_members(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    create = CreateChannel(
        channel=ChannelDefinition(channel_id=_TEAM, name=ChannelName("Team")),
        message_id=MessageId("created"),
        occurred_at=_AT,
    )
    rename = RenameChannel(
        channel_id=_TEAM,
        name=ChannelName("Crew"),
        message_id=MessageId("renamed"),
        occurred_at=_AT,
    )
    join = AddChannelMember(
        channel_id=_TEAM,
        endpoint_id=AGENT,
        message_id=MessageId("joined"),
        occurred_at=_AT,
    )
    await refuse(
        store,
        CHANNEL_COMMANDS,
        ADD_MEMBER,
        join,
        error=CommunicationTransitionError,
        match="channel does not exist",
    )
    for number, (name, data) in enumerate(
        ((CREATE_CHANNEL, create), (RENAME_CHANNEL, rename), (ADD_MEMBER, join))
    ):
        await commit(store, CHANNEL_COMMANDS, name, data, command_id=f"open-{number}")
    await refuse(
        store,
        CHANNEL_COMMANDS,
        CREATE_CHANNEL,
        create,
        error=CommunicationTransitionError,
        match="duplicate channel creation",
    )
    await refuse(
        store,
        CHANNEL_COMMANDS,
        ADD_MEMBER,
        join,
        error=CommunicationTransitionError,
        match="duplicate membership",
    )

    close = CloseChannel(
        channel_id=_TEAM,
        message_id=MessageId("closed"),
        membership_message_ids=(MessageId("left"),),
        occurred_at=_AT,
    )
    assert await commit(
        store, CHANNEL_COMMANDS, CLOSE_CHANNEL, close, command_id="close"
    ) == ("communication.member_removed", "communication.channel_closed")
    closed = await store.read(lambda rows: rows.get(CHANNEL, str(_TEAM)))
    assert closed is not None
    assert (closed.definition.name, closed.is_open) == ("Crew", False)
    assert not await store.read(lambda rows: rows.where(MEMBERSHIP, "channel", _TEAM))

    for name, data, error, match in (
        (CLOSE_CHANNEL, close, ContextCommandRefused, "decide_close_channel"),
        (RENAME_CHANNEL, rename, ContextCommandRefused, "decide_rename_channel"),
        (ADD_MEMBER, join, CommunicationTransitionError, "requires open channel"),
    ):
        await refuse(store, CHANNEL_COMMANDS, name, data, error=error, match=match)
    await store.log.close()


async def test_a_member_leaves_once(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    leave = RemoveChannelMember(
        channel_id=CONVERSATION,
        endpoint_id=PERSON,
        message_id=MessageId("left"),
        occurred_at=_AT,
    )
    await commit(store, CHANNEL_COMMANDS, REMOVE_MEMBER, leave, command_id="leave")
    await refuse(
        store,
        CHANNEL_COMMANDS,
        REMOVE_MEMBER,
        leave,
        error=CommunicationTransitionError,
        match="membership does not exist",
    )
    await store.log.close()


async def test_a_read_cursor_only_moves_forward(tmp_path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, *channel_rows(_TEAM, PERSON)
    )
    for number in range(60):
        await store.run(
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post(f"m{number}"),
            command_id=f"post-{number}",
        )

    def advance(
        target: str, fact: str, channel=CONVERSATION
    ) -> AdvanceChannelReadCursor:
        return AdvanceChannelReadCursor(
            channel_id=channel,
            reader_endpoint_id=PERSON,
            through_message_id=MessageId(target),
            message_id=MessageId(fact),
            occurred_at=_AT,
        )

    async def cursor() -> str:
        held = await store.read(
            lambda rows: rows.get(READ_CURSOR, CONVERSATION, PERSON)
        )
        assert held is not None
        return held.through_message_id

    # The first target lies further back than one page of the Channel.
    for target, reached in (("m2", "m2"), ("m40", "m40"), ("m30", "m40")):
        await commit(
            store,
            CHANNEL_COMMANDS,
            ADVANCE_READ_CURSOR,
            advance(target, f"read-{target}"),
            command_id=f"read-{target}",
        )
        assert await cursor() == reached
    for data, match in (
        (advance("absent", "read-absent"), "cursor target does not exist"),
        (advance("m1", "read-other", _TEAM), "belongs to another channel"),
        (
            advance("m1", "read-none").model_copy(update={"reader_endpoint_id": CHAT}),
            "reader membership required",
        ),
    ):
        await refuse(
            store,
            CHANNEL_COMMANDS,
            ADVANCE_READ_CURSOR,
            data,
            error=CommunicationTransitionError,
            match=match,
        )
    await store.log.close()


def _subject(fact: object) -> object:
    if isinstance(fact, EndpointRegistered):
        return fact.endpoint.endpoint_id
    if isinstance(fact, ChannelCreated):
        return (fact.channel.channel_id, fact.channel.name)
    assert isinstance(fact, MemberAdded)
    return (fact.channel_id, fact.endpoint_id)


async def test_a_new_context_talks_with_its_person_and_its_parent(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    parent = ContextId("context-0")
    await store.step(
        lambda tx: tx.put(tx.context.model_copy(update={"parent_context_id": parent}))
    )
    own, above = agent_endpoint(CONTEXT).descriptor, agent_endpoint(parent).descriptor
    assert isinstance(own, ContextEndpointDescriptor)
    assert isinstance(above, ContextEndpointDescriptor)
    opening = OpenContext(
        context_id=CONTEXT,
        provisioning_message_id=MessageId("provisioned"),
        initial_responsible=own,
        parent_endpoint=above,
        message_id=MessageId("opening"),
        occurred_at=_AT,
        source=SOURCE,
    )
    # Only the conversations: the rest of `context.open` is not written here.
    opens = CommandName("test.open_channels")
    commands = {opens: row_command(OpenContext, open_own_channels)}
    await refuse(
        store,
        commands,
        opens,
        opening.model_copy(update={"parent_endpoint": None}),
        error=ContextCommandRefused,
        match="required exactly for a child Context",
    )
    result = await store.run(commands, opens, opening, command_id="open")
    assert result.transaction is not None
    # The facts are the ones a Context has always opened with.
    command_id = derive_downstream_command_id(
        opening.message_id, CommandName("communication.open_context")
    )
    facts = result.transaction.facts
    assert [str(fact.meta.id) for fact in facts] == [
        str(derive_message_id(command_id, ordinal)) for ordinal in range(len(facts))
    ]
    said = [
        (str(fact.meta.name).removeprefix("communication."), _subject(fact.data))
        for fact in facts
    ]
    above_id, person = agent_endpoint(parent).endpoint_id, str(PERSON)
    upward = parent_context_channel_id(CONTEXT, parent)
    assert said == [
        ("endpoint_registered", AGENT),
        ("endpoint_registered", above_id),
        ("channel_created", (upward, "Parent conversation")),
        ("member_added", (upward, AGENT)),
        ("member_added", (upward, above_id)),
        ("endpoint_registered", person),
        ("channel_created", (CONVERSATION, "Conversation")),
        ("member_added", (CONVERSATION, AGENT)),
        ("member_added", (CONVERSATION, person)),
    ]
    await store.log.close()
