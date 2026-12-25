"""An Agent's work is over once nothing in it runs or waits for the person."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    post,
)
from helpers.message_sends import message_send
from helpers.work_rows import queued_inference, subscribes
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.kernel.communication.channel_records import ChannelReadCursor
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.idle_rows import person_waits, work_at_hand
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MESSAGE, context_of
from perdura.kernel.delivery.models import DeliveryError, DeliveryErrorCategory
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.messaging.rows import RowPage
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from pydantic import BaseModel

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.recovery")]


def _ended(phase: InferencePhase) -> InferenceAdmission:
    return queued_inference(
        "one",
        lifecycle=InferenceLifecycle(
            phase=phase,
            terminal_message_id=MessageId("one-ended"),
            settled_at=OccurredAt(5.0),
            failure=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="No answer."),
                exit_code=1,
                agent_sentence="The model did not answer.",
            )
            if phase is InferencePhase.FAILED
            else None,
        ),
    )


_DONE = (*CONVERSATION_ROWS, _ended(InferencePhase.SUCCEEDED))


async def _open(path: Path, *rows: BaseModel) -> ContextStore:
    return await open_context_store(path / "context.sqlite", *rows)


async def _settled(store: ContextStore) -> bool:
    return await store.read(
        lambda rows: work_at_hand(rows, lambda _entry: False) is None
        and not person_waits(rows)
    )


async def _posts(store: ContextStore, data: PostCommunicationMessage) -> None:
    await store.run(
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        data,
        command_id=f"post-{data.message.message_id}",
    )


async def test_only_an_open_failure_waits_for_the_person(tmp_path: Path) -> None:
    store = await _open(tmp_path, *CONVERSATION_ROWS)
    for phase, settled in (
        (InferencePhase.SUCCEEDED, True),
        (InferencePhase.CANCELLED, True),
        (InferencePhase.FAILED, False),
    ):
        await store.step(lambda tx, ended=phase: tx.put(_ended(ended)))
        assert await _settled(store) is settled
    # A failure in a closed Context asks nobody for anything.
    await store.step(
        lambda tx: tx.put(
            context_of(tx).model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    assert await _settled(store)
    await store.log.close()


@pytest.mark.parametrize(
    "row",
    [
        subscribes("rule", "item"),
        subscribes("rule", "item").model_copy(update={"paused": True}),
        message_send(
            "card",
            error=DeliveryError(
                category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="Refused"
            ),
        ),
    ],
)
async def test_a_rule_or_an_unread_failure_keeps_it(
    tmp_path: Path, row: BaseModel
) -> None:
    store = await _open(tmp_path, *_DONE)
    assert await _settled(store)
    await store.step(lambda tx: tx.put(row))
    assert not await _settled(store)
    await store.log.close()


async def test_a_paused_context_is_not_settled(tmp_path: Path) -> None:
    store = await _open(tmp_path, *_DONE)
    await store.step(
        lambda tx: tx.put(context_of(tx).model_copy(update={"paused": True}))
    )
    assert not await _settled(store)
    await store.log.close()


async def test_a_message_the_person_has_not_seen_keeps_it(tmp_path: Path) -> None:
    store = await _open(tmp_path, *_DONE)
    # What the person wrote is no news to them.
    await _posts(store, post("mine"))
    assert await _settled(store)
    await _posts(store, post("answer", sender=AGENT))
    assert not await _settled(store)

    def number(rows: ContextRows) -> int:
        return next(
            number
            for number, held in rows.page(MESSAGE, RowPage())
            if held.message_id == "answer"
        )

    seen = ChannelReadCursor(
        channel_id=CONVERSATION,
        reader_endpoint_id=PERSON,
        through_message_id=MessageId("answer"),
        through_index=await store.read(number),
    )
    await store.step(lambda tx: tx.put(seen))
    assert await _settled(store)
    await _posts(store, post("later", sender=AGENT, at=3.0))
    assert not await _settled(store)
    await store.log.close()


async def test_only_its_own_unanswered_card_keeps_it(tmp_path: Path) -> None:
    store = await _open(tmp_path, *_DONE)
    content = InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=CONTEXT,
        run_id=None,
        request=ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION, title="Go?", body="Go on?"
        ),
    )
    await _posts(store, post("card", sender=AGENT, content=content))
    assert not await _settled(store)
    # The same card, shown here for another Context.
    card = await store.read(lambda rows: rows.get(MESSAGE, "card"))
    assert card is not None
    other = content.model_copy(update={"context_id": ContextId("other")})
    await store.step(lambda tx: tx.put(card.model_copy(update={"content": other})))
    assert await _settled(store)
    await store.log.close()
