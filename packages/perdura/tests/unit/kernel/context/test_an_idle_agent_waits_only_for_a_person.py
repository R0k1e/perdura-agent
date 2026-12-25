"""An idle native Agent waits only for a reply when its open work awaits a person."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.context.reply_wait import waits_only_for_reply
from perdura.kernel.context.work.commands import CREATE_WORK, UPDATE_WORK
from perdura.kernel.context.work.models import CreateWorkItem, UpdateWorkItem
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkWait, WorkWaitKind
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_OWNER = ContextId("waiting-owner")
_PEER = ContextId("waiting-peer")

_CARD = InteractionRequestContent(
    kind=MessageContentKind.INTERACTION_REQUEST,
    context_id=_OWNER,
    run_id=None,
    request=ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION,
        title="Send the draft?",
        body="It is ready.",
    ),
)


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    """A Workspace that asked its person twice and wrote to its parent Agent."""

    held = await open_lived_context(
        tmp_path / "domain.db",
        context_id=_OWNER,
        parent=_PEER,
        layer=AgentRole.WORKSPACE,
    )
    try:
        sender = context_endpoint_id(_OWNER)
        person = operator_channel_id(_OWNER)
        for name, channel, fields in (
            ("card", person, {"content": _CARD}),
            ("question", person, {}),
            ("to-agent", parent_context_channel_id(_OWNER, _PEER), {}),
        ):
            await held.happens(
                POST_MESSAGE,
                post(name, sender=sender, channel_id=channel, **fields),
            )
        yield held
    finally:
        await held.close()


async def _open_work(context: LivedContext, *waits: WorkWait | None) -> None:
    for index, wait in enumerate(waits):
        identity = WorkItemId(f"item-{index}")
        await context.happens(
            CREATE_WORK,
            CreateWorkItem(
                work_item_id=identity,
                context_id=_OWNER,
                goal=f"Item {index}",
                initial_refs=(MessageId("card"),),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId(f"{identity}-created"),
                occurred_at=OccurredAt(context.time),
            ),
        )
        if wait is not None:
            await context.happens(
                UPDATE_WORK,
                UpdateWorkItem(
                    work_item_id=identity,
                    waiting_for=wait,
                    message_id=MessageId(f"{identity}-waits"),
                    occurred_at=OccurredAt(context.time),
                ),
            )


def _message(target: str) -> WorkWait:
    return WorkWait(kind=WorkWaitKind.MESSAGE, target_id=target)


async def test_an_agent_with_nothing_open_waits_for_nothing(
    context: LivedContext,
) -> None:
    assert not await context.store.read(waits_only_for_reply)


async def test_open_work_waiting_on_a_card_or_a_question_to_a_person_waits_only_for_a_reply(
    context: LivedContext,
) -> None:
    await _open_work(context, _message("card"), _message("question"))
    assert await context.store.read(waits_only_for_reply)


@pytest.mark.parametrize(
    "wait",
    [
        None,
        _message("to-agent"),
        _message("missing"),
        WorkWait(kind=WorkWaitKind.OPERATION, target_id="o_running"),
        WorkWait(kind=WorkWaitKind.WORK_ITEM, target_id="item-0"),
    ],
    ids=["no-wait", "agent-message", "unknown-message", "operation", "work-item"],
)
async def test_open_work_awaiting_anything_but_a_person_is_more_than_a_reply(
    context: LivedContext, wait: WorkWait | None
) -> None:
    await _open_work(context, _message("card"), wait)
    assert not await context.store.read(waits_only_for_reply)
