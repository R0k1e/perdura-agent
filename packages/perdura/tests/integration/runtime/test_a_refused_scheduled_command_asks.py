"""A scheduled command refused a permission asks for it, bound to its subscription.

A real Host, sandbox and Schedule service run the timers; the Agent's turns
are scripted. A workspace Agent schedules a shell command that appends to a
note outside its workspace, then parks. The sandbox refuses the write. Each
refused firing still fails and wakes the Agent, and the subscription raises
one card naming itself and the refused path.

Scenarios:
- Allow once lets the next firings write, and a scheduled command in the next
  goal asks again;
- refused firings while the card waits raise no second card;
- a denial leaves the firings refused and the subscription pauses.
"""

from __future__ import annotations

import json
import tempfile
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from perdura.abi.execution.sandbox_policy import EscalationKind
from perdura.abi.plugin.events import EventSubscriptionStatus, TimerEventSource
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import SubscriptionAction, SubscriptionSourceKind
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]

_GOAL = "Keep the vault note up to date on a schedule."
_AGAIN = "Schedule the vault note again."
_NAME = "vault note"
# A firing that comes while one command runs and another waits is not run, so
# how many firings it takes to run three commands depends on how long each
# command takes. These many outlast any command a working Host runs; the third
# refused command pauses the schedule, which cancels the firings left.
_FIRES_UNTIL_PAUSED = 100


class _ByAgentServer(QueuedInferenceServer):
    """Answers each goal from its own script; Personal gets nothing."""

    def __init__(self, scripts: Mapping[str, Sequence[ScriptedTurn]]) -> None:
        super().__init__(())
        self._scripts = {marker: deque(turns) for marker, turns in scripts.items()}

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        asked = json.dumps(request.payload)
        for marker, turns in reversed(self._scripts.items()):
            if marker in asked:
                return turns.popleft() if turns else None
        return None


@pytest.fixture
def note() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix="perdura-vault-",
        # Outside the workspace and the Task's private /tmp view.
        dir="/var/tmp",
    ) as directory:
        path = Path(directory).resolve() / "log.md"
        path.write_text("", encoding="utf-8")
        yield path


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted note path and timer numbers are quoted into this fixed subscribe-and-park producer; the subscription runs one bash append to that note.",
)
def _schedule(note: Path, *, every: float, fires: int) -> str:
    command = ["bash", "-c", f"printf tick >> {note}"]
    return (
        "job = await events.subscribe(\n"
        f"    source=events.source.timer.every({every}, max_fires={fires}),\n"
        f"    action=events.action.spawn({command!r}),\n"
        f"    name={_NAME!r},\n"
        ")\n"
        "await suspend()"
    )


# Every refused firing wakes the Agent; it ends once its last firing reported.
_UNTIL_ENDED = execute_python_turn(
    "Reading what the schedule reported.",
    """ended = any(
    isinstance(item.gist, dict) and item.gist.get("subscription_ended")
    for item in me.mailbox[me.step]
)
if not ended:
    await suspend()
return 'scheduled'""",
)
_PARK = execute_python_turn("Waiting for the schedule.", "await suspend()")


def _cards(state: ContextState) -> list[PostedCommunicationMessage]:
    return [
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _schedules(state: ContextState):
    return [
        record
        for record in state.events.subscriptions
        if isinstance(record.subscription.source, TimerEventSource)
    ]


def _asked(count: int) -> Callable[[ContextState], bool]:
    return lambda state: len(_cards(state)) >= count


def _paused(state: ContextState) -> bool:
    return any(
        record.status is EventSubscriptionStatus.PAUSED for record in _schedules(state)
    )


def _card_for(state: ContextState, note: Path) -> PostedCommunicationMessage:
    """The one card, which names the scheduled command and the refused path."""

    [card] = [
        message
        for message in _cards(state)
        if interaction_response_for(state.communication, message.message_id) is None
    ]
    content = card.content
    assert isinstance(content, InteractionRequestContent)
    assert content.run_id is None
    [record] = [
        record
        for record in _schedules(state)
        if record.subscription.subscription_id == content.subscription_id
    ]
    request = content.request
    assert isinstance(request, ApprovalRequest)
    [item] = request.always_allow
    assert (item.kind, item.target) == (EscalationKind.WRITE_OUTSIDE, str(note))
    [action] = [
        permission.action
        for permission in request.permissions
        if permission.action is not None
    ]
    assert isinstance(action, SubscriptionAction)
    assert action.source is SubscriptionSourceKind.SCHEDULED_COMMAND
    assert action.subscription == record.subscription.name == _NAME
    return card


async def _answer(
    host: LaneHost, context_id: str, card: PostedCommunicationMessage, decision: str
) -> None:
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


async def _workspace(host: LaneHost, goal: str) -> str:
    await personal_context_id(host)
    created = await host.http.post(
        "/api/v1/contexts",
        json={"goal": goal, "spec": {"model_id": "fake-model", "mcp_servers": []}},
        headers=headers(f"create-{goal}", f"create-{goal}"),
    )
    assert created.status_code == 200, created.text
    return created.json()["context_id"]


async def test_allow_once_lets_the_next_firings_write_and_the_next_goal_asks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, note: Path
) -> None:
    scripts = {
        _GOAL: (
            execute_python_turn(
                "Scheduling the note.", _schedule(note, every=3.0, fires=4)
            ),
            *(_UNTIL_ENDED,) * 6,
        ),
        # Only the next goal's turns name it; the first goal's never do.
        _AGAIN: (
            execute_python_turn(
                "Scheduling the note again.", _schedule(note, every=1.0, fires=3)
            ),
            *(_PARK,) * 6,
        ),
    }
    with _ByAgentServer(scripts) as server:
        await configure_local_provider(tmp_path / "once", server.port, monkeypatch)
        async with open_lane_host(tmp_path / "once") as host:
            state = host_server_state(host.app)
            workspace_id = await _workspace(host, _GOAL)
            asked = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_asked(1),
                what="the refused scheduled command asking for the note",
            )
            assert note.read_text(encoding="utf-8") == ""
            await _answer(host, workspace_id, _card_for(asked, note), "approve")
            finished = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=lambda current: current.record.goal_outcome is not None,
                what="the schedule writing the note and ending",
            )
            assert len(_cards(finished)) == 1
            [record] = _schedules(finished)
            assert record.status is EventSubscriptionStatus.EXHAUSTED
            assert "tick" in note.read_text(encoding="utf-8")
            written = note.read_text(encoding="utf-8")
            # The next goal holds nothing the schedule was allowed once.
            await post_directed_message(host, workspace_id, _AGAIN)
            again = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_asked(2),
                what="the next goal's scheduled command asking again",
            )
            _card_for(again, note)
            assert note.read_text(encoding="utf-8") == written


async def test_refused_firings_while_the_card_waits_raise_one_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, note: Path
) -> None:
    scripts = {
        _GOAL: (
            execute_python_turn(
                "Scheduling the note.",
                _schedule(note, every=0.5, fires=_FIRES_UNTIL_PAUSED),
            ),
            *(_PARK,) * 8,
        ),
    }
    with _ByAgentServer(scripts) as server:
        await configure_local_provider(tmp_path / "pending", server.port, monkeypatch)
        async with open_lane_host(tmp_path / "pending") as host:
            state = host_server_state(host.app)
            workspace_id = await _workspace(host, _GOAL)
            paused = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_paused,
                what="three refused firings pausing the schedule",
            )
            _card_for(paused, note)
            assert len(_cards(paused)) == 1
            assert note.read_text(encoding="utf-8") == ""


async def test_a_denial_leaves_the_firings_refused_and_the_schedule_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, note: Path
) -> None:
    scripts = {
        _GOAL: (
            execute_python_turn(
                "Scheduling the note.",
                _schedule(note, every=1.0, fires=_FIRES_UNTIL_PAUSED),
            ),
            *(_PARK,) * 8,
        ),
    }
    with _ByAgentServer(scripts) as server:
        await configure_local_provider(tmp_path / "denied", server.port, monkeypatch)
        async with open_lane_host(tmp_path / "denied") as host:
            state = host_server_state(host.app)
            workspace_id = await _workspace(host, _GOAL)
            asked = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_asked(1),
                what="the refused scheduled command asking for the note",
            )
            await _answer(host, workspace_id, _card_for(asked, note), "deny")
            paused = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_paused,
                what="the denied schedule pausing",
            )
            assert len(_cards(paused)) == 1
            [record] = _schedules(paused)
            assert record.spawn_failure_streak == 3
            assert note.read_text(encoding="utf-8") == ""
