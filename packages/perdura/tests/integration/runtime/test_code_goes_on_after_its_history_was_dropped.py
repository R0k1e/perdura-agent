"""Code goes on after its idle Context has dropped the history.

A Context drops the history it loaded once nothing used it for a while, also
while its code runs. The code's next call loads it again, and a call that ran
on meanwhile, within its code or past its end, still records its outcome.
"""

from __future__ import annotations

import gc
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
from perdura.abi.execution.syscall import OperationPhase
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context import actor
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.primitive.identities import ContextId

_IDLE_SECONDS = 0.5

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_CHILD_GOAL = "Hold the notes of the parent."

_SETUP = """import asyncio
from pathlib import Path
marker = Path(me.agentdir) / "go-on"
note = Path(me.agentdir) / "note.txt"
note.write_text("written before the wait")
early = await shell.spawn(["printf", "early"]).handle()
while not marker.exists():
    await asyncio.sleep(0.05)
"""
# Each is the first call of code that waited past the idle time.
_FIRST_CALLS = {
    "show-a-file": "await show(str(note))",
    "send-to-an-agent": 'await child.send(text="Still here")',
    "await-a-handle": 'assert (await early)["stdout"] == "early"',
    "read-a-channel": "assert (await me.dashboard.messages(limit=5))['messages']",
}
_ASK = """card = me.dashboard.request_choice(
    "Pick",
    body="Pick one.",
    options=[{"value": "red", "label": "Red"}, {"value": "blue", "label": "Blue"}],
)
assert (await card)["value"] == "red"
await me.dashboard.send("Picked.")"""
# Each call begins before the idle time and ends after it.
_LONG_CALLS = {
    "a-command": """done = await shell.spawn(["bash", "-c", wait, str(marker)], timeout=None)
assert done["stdout"] == 'late'""",
    "a-handle": """slow = await shell.spawn(["bash", "-c", wait, str(marker)], timeout=None).handle()
assert (await slow)["stdout"] == 'late'""",
    "a-settled-and-a-running-handle": """import asyncio
early = await shell.spawn(["printf", "early"]).handle()
slow = await shell.spawn(["bash", "-c", wait, str(marker)], timeout=None).handle()
done = await asyncio.gather(early, slow)
assert [item["stdout"] for item in done] == ["early", "late"]""",
}
_WAIT = """from pathlib import Path
marker = Path(me.agentdir) / "go-on"
wait = 'until test -e "$0"; do sleep 0.05; done; printf late'
"""
_SLOW_COMMAND = """from pathlib import Path
marker = Path(me.agentdir) / "go-on"
wait = 'until test -e "$0"; do sleep 0.05; done; printf late'
slow = await shell.spawn(["bash", "-c", wait, str(marker)], timeout=None).handle()"""


async def _idle_past_the_limit(
    host: LaneHost, context_id: str, predicate: Callable[[ContextState], bool]
) -> None:
    """Let the Context stay idle well past the time its history is kept.

    `test_an_idle_context_drops_its_history_while_code_waits` alone requires that
    it drops the history: a Context that kept it would otherwise use up the
    observation budget in every test.
    """

    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: (
            state.code_runs.active_inference() is None and predicate(state)
        ),
        what="the inference to end",
    )
    await anyio.sleep(4 * _IDLE_SECONDS)


def _executing(state: ContextState) -> bool:
    return any(
        operation.phase is OperationPhase.EXECUTING
        for operation in state.current_operations.operations
    )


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


async def test_an_idle_context_drops_its_history_while_code_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    # The code waits while a command that it started runs.
    turns: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Wait.", _WAIT + _LONG_CALLS["a-handle"], background=True),
        *(["Noted."] * 6),
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Wait for it")
            await _idle_past_the_limit(host, context_id, _executing)
            await _history_dropped(host, context_id)
            _go_on(tmp_path, context_id)
            await _settled(host, context_id, 1)


def _whole_histories(context_id: str) -> int:
    """How many states of the Context with its whole history are in memory."""

    gc.collect()
    return sum(
        type(held) is ContextState
        and held.log_position > 0
        and held.record.context_id == context_id
        for held in gc.get_objects()
    )


async def test_nothing_holds_a_history_the_context_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    async with scripted_inference(tmp_path, monkeypatch, ("Noted.",)):
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Take a note")
            await _idle_past_the_limit(
                host, context_id, lambda state: bool(state.code_runs.admissions)
            )
            await _history_dropped(host, context_id)
            # The Context now waits for its next change, which may never come.
            await anyio.wait_all_tasks_blocked()
            assert _whole_histories(context_id) == 0


@pytest.mark.parametrize("call", tuple(_FIRST_CALLS))
async def test_code_that_waited_past_the_idle_time_makes_a_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    # Only the call that sends has a child: a child's own posts load the history.
    child = (
        f"child = await agents.create({_CHILD_GOAL!r})\n"
        if call == "send-to-an-agent"
        else ""
    )
    turns: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Wait.", child + _SETUP + _FIRST_CALLS[call], background=True),
        *(["Noted."] * 6),
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        if child:
            inference.answer_when(_CHILD_GOAL, "Ready.")
            inference.answer_when("Still here", "Good.")
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Wait for me")
            await _idle_past_the_limit(
                host, context_id, lambda state: bool(state.code_runs.running)
            )
            _go_on(tmp_path, context_id)
            await _settled(host, context_id, 1)


@pytest.mark.parametrize("call", tuple(_LONG_CALLS))
async def test_a_call_that_ran_past_the_idle_time_returns_to_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    turns: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Wait.", _WAIT + _LONG_CALLS[call], background=True),
        *(["Noted."] * 6),
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Wait for it")
            await _idle_past_the_limit(host, context_id, _executing)
            _go_on(tmp_path, context_id)
            await _settled(host, context_id, 1)


async def test_code_goes_on_when_its_card_is_answered_after_the_idle_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)
    turns = (code_tool_turn("Ask.", _ASK, background=True), *(["Noted."] * 6))
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Ask me")
            await _idle_past_the_limit(
                host, context_id, lambda state: bool(_cards(state))
            )
            await _pick_red(host, context_id)
            await _settled(host, context_id, 1)


async def test_a_call_that_outlives_its_code_records_its_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", _IDLE_SECONDS)

    turns: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Start a slow command and leave it.", _SLOW_COMMAND),
        "It runs.",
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
                and not state.code_runs.running
                and _executing(state),
            )
            _go_on(tmp_path, context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: not _executing(state),
                what="the outcome of the command to be recorded",
            )
            await _history_dropped(host, context_id)
            await post_directed_message(host, context_id, "Read it")
            await _settled(host, context_id, 2)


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
