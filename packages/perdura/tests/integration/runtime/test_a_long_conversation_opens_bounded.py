"""A Context with hundreds of Messages opens holding only a bounded few.

Personal posts hundreds of Messages to its person and delivers them. After a
restart its current view holds each Channel's recent and unread Messages
only, and no history is loaded. An old Message still reads back unchanged by id and from
the Channel's history pages, and a person's reply to it still threads under it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    WAIT_FOR_RESULT_SECONDS,
    code_tool_turn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.held_messages import RECENT_MESSAGES_PER_CHANNEL
from perdura.kernel.context.history_not_loaded import MessageNotLoaded
from perdura.kernel.context.state import CurrentContextState
from perdura.kernel.delivery.sends import open_sends
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

# More than one history page of 200, and many times what a view may hold.
_POSTED = 300
_POST_THE_LOG = code_tool_turn(
    "Posting the whole log.",
    "import asyncio\n"
    f"for start in range(0, {_POSTED}, 50):\n"
    "    await asyncio.gather(*(me.dashboard.send(f'log entry {index}') "
    "for index in range(start, start + 50)))\n" + return_expression(),
    wait=WAIT_FOR_RESULT_SECONDS,
)
_RETURN = execute_python_turn("Nothing more to do.", return_expression())


async def _history(host: LaneHost, context_id: str) -> list[dict]:
    """Every Message of the operator Channel, oldest first, page by page."""

    channel = operator_channel_id(ContextId(context_id))
    messages: list[dict] = []
    cursor: str | None = None
    while True:
        page = await host.http.get(
            f"/api/v1/contexts/{context_id}/channels/{channel}/messages",
            params={"limit": 200} | ({} if cursor is None else {"cursor": cursor}),
            headers=headers("history", "history"),
        )
        assert page.status_code == 200, page.text
        body = page.json()
        messages[:0] = body["messages"]
        if not body["has_more"]:
            return messages
        cursor = body["next_cursor"]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script posts a long log and the test restarts the Host to read it back without dependency acquisition.",
)
async def test_a_long_conversation_opens_bounded_and_reads_old_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, (_POST_THE_LOG,)) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            await converse(host, personal_id, "Post the log")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: inference.unserved_turns == 0 and parked(state),
                what="Personal to post the log and go idle",
            )
            # The view holds a Message while its delivery is unsettled.
            complete = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: not open_sends(state.current_operations),
                what="every posted Message to be delivered",
            )
            before = await _history(host, personal_id)
    logged = {
        message.content.text: message
        for message in complete.communication.all_messages()
        if isinstance(message.content, TextMessageContent)
        and message.content.text.startswith("log entry ")
    }
    assert len(logged) == _POSTED
    oldest_text, oldest = next(iter(logged.items()))

    async with scripted_inference(root, monkeypatch, (_RETURN,)) as inference:
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            context = ContextId(personal_id)
            current = await runtime.current(context)
            assert isinstance(current, CurrentContextState)
            communication = current.communication
            assert not communication.is_complete
            assert communication.message_count == len(
                complete.communication.all_messages()
            )
            # Each of the two Channels holds its recent Messages, and what
            # the person has not read yet; nothing near the whole log.
            assert len(communication.messages) < 4 * RECENT_MESSAGES_PER_CHANNEL
            assert communication.latest_message() == (
                complete.communication.latest_message()
            )
            with pytest.raises(MessageNotLoaded):
                communication.find_message(oldest.message_id)
            assert runtime.contexts.history_loads(context) == 0

            assert await runtime.contexts.read_message(context, oldest.message_id) == (
                oldest
            )
            assert (
                await runtime.contexts.read_message(
                    context, MessageId("no-such-message")
                )
                is None
            )
            assert runtime.contexts.history_loads(context) == 0
            assert await _history(host, personal_id) == before

            channel = operator_channel_id(context)
            replied = await host.http.post(
                f"/api/v1/contexts/{personal_id}/channels/{channel}/messages",
                json={
                    "message": "About the first entry",
                    "reply_to_message_id": str(oldest.message_id),
                },
                headers=headers("reply-old", "reply-old"),
            )
            assert replied.status_code == 200, replied.text
            thread = await host.http.get(
                f"/api/v1/contexts/{personal_id}/channels/{channel}/reply-thread",
                params={"anchor": str(oldest.message_id)},
                headers=headers("thread", "thread"),
            )
            assert thread.status_code == 200, thread.text
            assert thread.json()["root"]["data"]["text"] == oldest_text
            assert [reply["data"]["text"] for reply in thread.json()["replies"]] == [
                "About the first entry"
            ]
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: inference.unserved_turns == 0 and parked(state),
                what="Personal to answer the reply and go idle",
            )
