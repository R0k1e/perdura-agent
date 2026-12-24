"""A Context keeps the history it loaded while its code or calls run.

Every call of running code reads the Operations it belongs to, and a call that
outlives its code records its outcome on one. An idle Context drops them with
its history, so it does so only once nothing runs.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.computing_step import private_marker
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    ScriptedTurn,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context import actor
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.primitive.identities import ContextId

_IDLE_SECONDS = 0.05

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_CHILD_GOAL = "Hold the notes of the parent."

_BEFORE_THE_WAIT = f"""import asyncio
from pathlib import Path
marker = Path(me.agentdir) / "go-on"
note = Path(me.agentdir) / "note.txt"
note.write_text("written before the wait")
child = await agents.create({_CHILD_GOAL!r})
early = await shell.spawn(["printf", "early"]).handle()
"""
_AFTER_THE_WAIT = """
await show(str(note))
await child.send(text="Still here")
assert (await early)["stdout"] == "early"
"""
_WAIT_FOR_MARKER = (
    'await shell.spawn(["bash", "-c", '
    "'until test -e \"$0\"; do sleep 0.05; done; printf late', str(marker)])"
)
_WAITS = {
    "on-a-timer": "while not marker.exists():\n    await asyncio.sleep(0.05)",
    "on-a-command": _WAIT_FOR_MARKER,
    "on-an-answer": (
        "card = me.dashboard.request_choice('Pick', body='Pick one.', "
        "options=[{'value': 'red', 'label': 'Red'}, "
        "{'value': 'blue', 'label': 'Blue'}])\n"
        "assert (await card)['value'] == 'red'"
    ),
}


async def _idle_past_the_limit(
    host: LaneHost, context_id: str, predicate: Callable[[ContextState], bool]
) -> None:
    """Let the Context stay idle well past the time its history is kept."""

    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: (
            state.code_runs.active_inference() is None and predicate(state)
        ),
        what="the inference to end",
    )
    await anyio.sleep(20 * _IDLE_SECONDS)


def _go_on(root: Path, context_id: str) -> None:
    private_marker(
        context_shared_root(root, ContextId(context_id)), "go-on"
    ).write_text("now")


def _cards(state: ContextState) -> list[str]:
    return [
        str(message.message_id)
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
    ]


async def _pick_red(host: LaneHost, context_id: str) -> None:
    state = host_server_state(host.app).services.runtime.resident_state(
        ContextId(context_id)
    )
    (card,) = _cards(state)
    replied = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context_id))),
            "reply_to_message_id": card,
            "response": {"intent": "choose_one", "selected_value": "red"},
        },
        headers=headers("pick-red", "pick-red"),
    )
    assert replied.status_code == 200, replied.text


async def _settled(
    host: LaneHost, context_id: str, count: int
) -> tuple[CodeRunSettlement, ...]:
    ended = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: len(state.code_runs.settled) >= count,
        what=f"{count} CodeRuns to end",
    )
    for code in ended.code_runs.settled:
        assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
    return ended.code_runs.settled


async def _history_dropped(host: LaneHost, context_id: str) -> None:
    runtime = host_server_state(host.app).services.runtime
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not isinstance(
            await runtime.current(ContextId(context_id)), CurrentContextState
        ):
            await anyio.sleep(0.05)


@pytest.mark.parametrize("wait", tuple(_WAITS))
async def test_code_makes_calls_after_a_wait_longer_than_the_idle_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    turns: tuple[ScriptedTurn, ...] = (
        code_tool_turn(
            "Wait, then go on.",
            _BEFORE_THE_WAIT + _WAITS[wait] + _AFTER_THE_WAIT,
            background=True,
        ),
        *(["Noted."] * 6),
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        inference.answer_when(_CHILD_GOAL, "Ready.", by_input=True)
        inference.answer_when("Still here", "Good.", by_input=True)
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Wait for me")
            await _idle_past_the_limit(
                host,
                context_id,
                lambda state: bool(state.code_runs.running)
                and (wait != "on-an-answer" or bool(_cards(state))),
            )
            if wait == "on-an-answer":
                await _pick_red(host, context_id)
            else:
                _go_on(tmp_path, context_id)
            await _settled(host, context_id, 1)
            # With the code ended, the idle Context drops its history.
            await _history_dropped(host, context_id)


async def test_a_call_that_outlives_its_code_records_its_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    turns: tuple[ScriptedTurn, ...] = (
        code_tool_turn(
            "Start a slow command and leave it.",
            'from pathlib import Path\nmarker = Path(me.agentdir) / "go-on"\n'
            + _WAIT_FOR_MARKER.replace("await ", "slow = await ")
            + ".handle()",
        ),
        "It runs.",
        # The end of the call wakes the Agent.
        code_tool_turn("Read it.", 'assert (await slow)["stdout"] == "late"'),
        *(["Noted."] * 6),
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Start it")
            await _idle_past_the_limit(
                host,
                context_id,
                lambda state: bool(state.code_runs.settled)
                and not state.code_runs.running,
            )
            _go_on(tmp_path, context_id)
            await _settled(host, context_id, 2)
            await _history_dropped(host, context_id)


async def test_a_message_after_the_history_was_dropped_runs_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    turns: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Keep a number.", "kept = 41"),
        "Kept.",
        code_tool_turn(
            "Add one.", "assert kept + 1 == 42\nawait me.dashboard.send(str(kept + 1))"
        ),
        *(["Noted."] * 6),
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Keep 41")
            await _settled(host, context_id, 1)
            await _history_dropped(host, context_id)
            await post_directed_message(host, context_id, "Add one")
            await _settled(host, context_id, 2)
