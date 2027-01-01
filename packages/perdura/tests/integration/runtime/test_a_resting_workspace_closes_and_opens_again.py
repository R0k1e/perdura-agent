"""A running Host closes a Workspace at rest, and whatever reaches it opens it.

Each input is answered by one Inference and the Workspace closes again. A timer
is something to do, so no timer has to open a Workspace: the one that has a
timer stays open until it has fired for the last time.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns
from helpers.conversation_runs import personal_context_id
from helpers.event_rows import waiting_timers
from helpers.held_schedule_clock import HeldScheduleClock
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.resident_contexts import (
    ObservedResidency,
    answer,
    inferences,
    rest_after,
    returned,
    until,
)
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.reply_wait import rests_on_events
from perdura.kernel.context.rows import INFERENCE
from perdura.primitive.identities import ContextId, OccurredAt

pytestmark = pytest.mark.anyio

_REST_SECONDS = 0.5
_PROGRAM = """told_ws = await workspace.open('Keep told')
timed_ws = await workspace.open('Keep timed')"""


async def _answered_once_more(
    host: LaneHost, context_id: ContextId, before: int, what: str
) -> None:
    await until(
        host,
        context_id,
        lambda rows: returned(rows) and len(rows.all(INFERENCE)) > before,
        what,
    )
    assert await inferences(host, context_id) == before + 1


async def _next_firing(host: LaneHost, context_id: ContextId) -> OccurredAt:
    def due(rows: ContextRows) -> OccurredAt:
        (timer,) = waiting_timers(rows)
        assert timer.due_at is not None
        return timer.due_at

    contexts = host_server_state(host.app).services.runtime.contexts
    return await contexts.read(context_id, due)


async def test_a_message_opens_a_workspace_and_a_timer_keeps_one_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = HeldScheduleClock(monkeypatch)
    residency = ObservedResidency(monkeypatch)
    rest_after(tmp_path, _REST_SECONDS)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (execute_python_turn("Open them.", _PROGRAM), *("Noted.",) * 12),
    ) as inference:
        inference.answer_when(
            "start-the-timer",
            execute_python_turn(
                "Subscribe.",
                "ticks = await events.subscribe("
                "source=events.source.timer.every(3600.0, max_fires=1))",
            ),
        )
        async with open_lane_host(tmp_path) as host:
            personal = ContextId(await personal_context_id(host))
            await answer(host, personal, "Open two ledgers")
            ids = {
                str(entry.intent.instructions): entry.intent.context_id
                for entry in host_server_state(
                    host.app
                ).services.runtime.state.contexts.entries
                if entry.intent.context_id != personal
            }
            told, timed = ids["Keep told"], ids["Keep timed"]
            await answer(host, timed, "start-the-timer")
            # It may have rested before the message that starts its timer.
            rested = residency.closed[timed]

            await until(host, told, returned, "the end of its opening")
            await residency.closes(told, 1)
            assert not residency.resident(host, told)
            opened = await inferences(host, told)
            await answer(host, told, "Hello")
            assert await inferences(host, told) == opened + 1
            await residency.closes(told, 2)

            await residency.keeps(timed)
            assert residency.resident(host, timed)
            assert residency.closed[timed] == rested
            subscribed = await inferences(host, timed)
            clock.move_to(await _next_firing(host, timed))
            await _answered_once_more(host, timed, subscribed, "its timer")

            def timer_is_over(rows: ContextRows) -> bool:
                return not rests_on_events(rows)

            await until(host, timed, timer_is_over, "the last firing")
            await residency.closes(timed, rested + 1)
            assert not residency.resident(host, timed)

            # Personal is the person's way in and never closes.
            assert residency.resident(host, personal)
            assert residency.closed[personal] == 0


async def test_a_chat_message_reaches_a_workspace_at_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    residency = ObservedResidency(monkeypatch)
    rest_after(tmp_path, _REST_SECONDS)
    transport = ScriptedFeishuTransport(monkeypatch)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (*chat_activation_turns(transport.chat_id), *("Noted.",) * 8),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            try:
                chat = await attach_chat(host, inference, transport)
                workspace = ContextId(chat.context_id)
                # The account is the Instance's: its connection needs no owner here.
                await residency.closes(workspace, 1)
                assert not residency.resident(host, workspace)
                before = await inferences(host, workspace)
                await transport.message("wake-the-ledger", "Is the ledger there?")
                await _answered_once_more(host, workspace, before, "the chat message")
                assert "Is the ledger there?" in str(inference.received_payloads[-1])
                await residency.closes(workspace, 2)
                assert not residency.resident(host, workspace)
            finally:
                inference.release_first_response()
                transport.close()
