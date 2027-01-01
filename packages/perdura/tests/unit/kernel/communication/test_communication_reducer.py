"""Who may post a card, who may answer it, and that it is answered once."""

from pathlib import Path

from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    PERSON,
    channel_rows,
    post,
)
from helpers.row_commands import commit, refuse
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS, response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.primitive.identities import ChannelId, MessageId

_CARD = InteractionRequestContent(
    kind=MessageContentKind.INTERACTION_REQUEST,
    context_id=CONTEXT,
    run_id=None,
    request=ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Proceed?"
    ),
)


def _answer(confirmed: bool) -> InteractionResponseContent:
    return InteractionResponseContent(
        kind=MessageContentKind.INTERACTION_RESPONSE,
        response=ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION, confirmed=confirmed
        ),
    )


async def test_only_its_context_posts_a_card_where_its_person_reads(
    tmp_path: Path,
) -> None:
    alone = ChannelId("alone")
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, *channel_rows(alone, AGENT)
    )

    for data, error, match in (
        (
            post("forged", sender=PERSON, content=_CARD),
            ContextCommandRefused,
            "sent by its own Context",
        ),
        (
            post("unread", sender=AGENT, content=_CARD, channel_id=alone),
            CommunicationTransitionError,
            "requires a human IM member",
        ),
    ):
        await refuse(
            store, MESSAGE_COMMANDS, POST_MESSAGE, data, error=error, match=match
        )
    await store.log.close()


async def test_a_card_takes_one_answer_from_its_person(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await commit(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("card", sender=AGENT, content=_CARD),
        command_id="card",
    )
    assert await store.read(lambda rows: response_to(rows, MessageId("card"))) is None
    await refuse(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("self-answer", sender=AGENT, content=_answer(True), reply_to="card"),
        error=CommunicationTransitionError,
        match="authorized IM Endpoint",
    )
    await commit(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("yes", content=_answer(True), reply_to="card"),
        command_id="yes",
    )
    answered = await store.read(lambda rows: response_to(rows, MessageId("card")))
    assert answered is not None and answered.message_id == "yes"
    await refuse(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("no", content=_answer(False), reply_to="card"),
        error=CommunicationTransitionError,
        match="already resolved",
    )
    await store.log.close()


__all__: list[str] = []
