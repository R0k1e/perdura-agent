"""A Context with hundreds of Messages opens by reading a bounded few.

Personal posts hundreds of Messages to its person and delivers them. A Host
that starts again reads a bounded few of them, also in the reconciliation that
follows its start. An old Message still reads back unchanged by id and from the
Channel's history pages, and a person's reply to it still threads under it.
"""

from __future__ import annotations

from pathlib import Path

import anyio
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
from helpers.rows_read import record_rows_read
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MESSAGE
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_READ_AT_MOST = 80
_RECONCILIATION_DWELL_SECONDS = 4.0
# More than one history page of 200, and many times what a start may read.
_POSTED = 300
# Posted in parts, so that each wait bounds a part and not the whole log.
_PART = 50
_POST_A_PART = tuple(
    code_tool_turn(
        "Posting a part of the log.",
        "import asyncio\n"
        "await asyncio.gather(*(me.dashboard.send(f'log entry {index}') "
        f"for index in range({start}, {start + _PART})))\n" + return_expression(),
        wait=WAIT_FOR_RESULT_SECONDS,
    )
    for start in range(0, _POSTED, _PART)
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
    async with scripted_inference(root, monkeypatch, _POST_A_PART) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            for part in range(1, len(_POST_A_PART) + 1):
                await converse(host, personal_id, f"Post part {part} of the log")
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
                predicate=lambda state: not state.open_sends,
                what="every posted Message to be delivered",
            )
            before = await _history(host, personal_id)
    logged = {
        message.content.text: message
        for message in complete.messages
        if isinstance(message.content, TextMessageContent)
        and message.content.text.startswith("log entry ")
    }
    assert len(logged) == _POSTED
    oldest_text, oldest = next(iter(logged.items()))

    store = context_store_path(root, ContextId(personal_id))
    seen = record_rows_read(monkeypatch)
    async with scripted_inference(root, monkeypatch, (_RETURN,)) as inference:
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            context = ContextId(personal_id)
            # Startup reconciliation runs after the Host reports ready; give
            # it time to touch the Context.
            await anyio.sleep(_RECONCILIATION_DWELL_SECONDS)
            runtime.require_available(context)
            assert seen.of(store, MESSAGE) < _READ_AT_MOST

            def named(rows: ContextRows) -> tuple[object, ...]:
                return (
                    rows.get(MESSAGE, oldest.message_id),
                    rows.get(MESSAGE, "no-such-message"),
                )

            assert await runtime.read(context, named) == (oldest, None)
            assert seen.of(store, MESSAGE) < _READ_AT_MOST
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
