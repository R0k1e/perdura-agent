"""A parked workspace loads its history when it wakes, not when the Host starts.

Personal hands three tasks to three workspaces. Each takes an inference and
parks: the first and second wait for someone to speak, the third waits on a
ten-minute timer. After a restart, every workspace is supervised from its
current state. The timer's next firing wakes the third and a message wakes the
second; each loads its history once, runs its next inference and parks again.
The first is never woken and never loads its history.

The schedule clock is held by the test after the restart: the firing happens
when the test moves the clock to its due time, which comes before an idle
workspace is due for maintenance.

Personal also holds the handle of a parked workspace across a restart; its
next inference refreshes the handle without that workspace loading its history.
"""

from __future__ import annotations

import json
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import http_app_token
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    decode_message_log_checkpoint,
    encode_message_log_cursor,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.state import CurrentContextState
from perdura.primitive.identities import ContextId, InferenceAddress, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

# A reply that calls no tool ends the inference; the workspace stays open, idle.
_PARK = "Waiting for the person."

_WAIT_ON_A_TIMER_AND_PARK = execute_python_turn(
    "Checking the list every ten minutes, then parking.",
    """reminder = await events.subscribe(
    source=events.source.timer.every(600.0, max_fires=24),
)
"""
    + PARK_PROGRAM,
)

_PARK_AGAIN = "Woken; parking again."

_OPEN_TWO = execute_python_turn(
    "Handing them off.",
    """await workspace.open("Wait for the person")
await workspace.open("Answer the person")
None  # perdura-test: report returned""",
)

_OPEN_TIMED = execute_python_turn(
    "Handing it off.",
    'await workspace.open("Keep the reading list")\nNone  # perdura-test: report returned',
)

_OPEN_HELD = execute_python_turn(
    "Handing it off.",
    'held = await workspace.open("Wait for the person")\nNone  # perdura-test: report returned',
)


def _ended_inferences(state: ContextView) -> int:
    return sum(
        item.lifecycle is not None and item.lifecycle.phase is not InferencePhase.QUEUED
        for item in state.inferences
    )


def _parked_after(ended: int):
    return lambda state: _ended_inferences(state) > ended and parked(state)


def _children(host: LaneHost, parent_id: str) -> tuple[ContextId, ...]:
    """Personal's workspaces in provisioning order, the order a Host opens them."""

    directory = host_server_state(host.app).services.runtime.state.contexts
    return tuple(
        entry.intent.context_id
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    )


async def _hand_off(
    host: LaneHost,
    inference: QueuedInferenceServer,
    personal_id: str,
    request: str,
    opening: ScriptedTurn,
    count: int,
    turn: ScriptedTurn,
) -> tuple[ContextId, ...]:
    """One Personal inference opens `count` workspaces; each takes `turn` and parks.

    Every workspace is given the same turn, so the order the workspaces ask
    for theirs does not matter.
    """

    before = _children(host, personal_id)
    inference.enqueue_response(opening)
    for _ in range(count):
        inference.enqueue_response(turn)
    await converse(host, personal_id, request)
    opened = tuple(
        workspace
        for workspace in _children(host, personal_id)
        if workspace not in before
    )
    assert len(opened) == count
    for workspace_id in opened:
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=str(workspace_id),
            predicate=lambda state: inference.unserved_turns == 0 and parked(state),
            what="the workspace to take its inference and park",
        )
    return opened


class _HeldClock:
    """The schedule clock and command time, moved only by the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = OccurredAt(time())
        self._changed = anyio.Event()
        clock = self

        async def wait_until(_clock: SystemScheduleClock, due_at: OccurredAt) -> None:
            while float(due_at) > float(clock.now):
                await clock._changed.wait()

        monkeypatch.setattr(SystemScheduleClock, "now", lambda _: float(clock.now))
        monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
        monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _: clock.now)

    def move_to(self, instant: float) -> None:
        self.now = OccurredAt(instant)
        previous, self._changed = self._changed, anyio.Event()
        previous.set()


async def test_parked_workspaces_load_their_history_only_when_they_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with pytest.MonkeyPatch.context() as first_host:
        async with scripted_inference(root, first_host, ()) as inference:
            async with open_lane_host(root) as host:
                personal_id = await permitted_personal_context(host)
                # Provisioning order is the order a starting Host opens them.
                idle, spoken_to = await _hand_off(
                    host, inference, personal_id, "Hand both off.", _OPEN_TWO, 2, _PARK
                )
                (timed,) = await _hand_off(
                    host,
                    inference,
                    personal_id,
                    "Hand the list off.",
                    _OPEN_TIMED,
                    1,
                    _WAIT_ON_A_TIMER_AND_PARK,
                )
                runtime = host_server_state(host.app).services.runtime
                seqs = {
                    workspace: _ended_inferences(
                        ContextView(await runtime.current(workspace))
                    )
                    for workspace in (idle, spoken_to, timed)
                }

    clock = _HeldClock(monkeypatch)
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            runtime = state.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            contexts = runtime.contexts

            # The timer firing wakes the timed workspace on its Work wait.
            opened = await runtime.current(timed)
            assert isinstance(opened, CurrentContextState)
            (subscription,) = (
                record
                for record in opened.events.subscriptions
                if record.subscription.origin.value == "agent"
            )
            (due,) = (
                schedule.due_at
                for schedule in opened.schedules.pending()
                if getattr(schedule.target, "subscription_id", None)
                == subscription.subscription.subscription_id
            )
            inference.enqueue_response(_PARK_AGAIN)
            clock.move_to(float(due))
            fired = await wait_for_context_state(
                state,
                context_id=str(timed),
                predicate=_parked_after(seqs[timed]),
                what="the timer firing to wake the workspace and park it again",
            )
            assert (
                fired.subscription(subscription.subscription.subscription_id).fire_count
                == 1
            )
            assert contexts.history_loads(timed) == 1

            # The timed workspace opens last, so the others have started:
            # neither loaded its history for being parked.
            for workspace in (idle, spoken_to):
                assert isinstance(await runtime.current(workspace), CurrentContextState)
                assert contexts.history_loads(workspace) == 0

            # A message wakes the second workspace, which loads its history once.
            inference.enqueue_response(_PARK_AGAIN)
            await post_directed_message(host, str(spoken_to), "Are you there?")
            await wait_for_context_state(
                state,
                context_id=str(spoken_to),
                predicate=_parked_after(seqs[spoken_to]),
                what="the message to wake the workspace and park it again",
            )
            woken = await runtime.current(spoken_to)
            assert not isinstance(woken, CurrentContextState)
            assert contexts.history_loads(spoken_to) == 1

            path = (
                f"/api/v1/contexts/{idle}/channels/{operator_channel_id(idle)}/events"
            )
            async with serve_http_app(host.app) as base_url:
                async with served_app_client(
                    base_url, token=http_app_token(host.app)
                ) as client:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        async with client.stream("GET", path) as response:
                            assert response.status_code == 200
                            async for line in response.aiter_lines():
                                if line == ": keepalive":
                                    break
                            else:
                                pytest.fail("Channel stream closed before keepalive")

            # The first workspace was never woken and never loaded its history.
            assert isinstance(await runtime.current(idle), CurrentContextState)
            assert contexts.history_loads(idle) == 0
            assert contexts.history_loads(timed) == 1
            assert inference.unserved_turns == 0


async def test_a_held_handle_refreshes_without_loading_its_workspace_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with pytest.MonkeyPatch.context() as first_host:
        async with scripted_inference(root, first_host, ()) as inference:
            async with open_lane_host(root) as host:
                personal_id = await permitted_personal_context(host)
                (parked,) = await _hand_off(
                    host, inference, personal_id, "Hand it off.", _OPEN_HELD, 1, _PARK
                )

    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            # Personal's next inference starts with the held handle refreshed
            # and reads it.
            inference.enqueue_response(
                execute_python_turn(
                    "Reading the workspace I opened.",
                    """await held.state()
assert held.lifecycle.value == "open"
None  # perdura-test: report returned""",
                )
            )
            inference_id = await converse(
                host, personal_id, "How is the workspace doing?"
            )
            personal = ContextView(await runtime.current(ContextId(personal_id)))
            (read,) = personal.code_runs_of(InferenceAddress(inference_id))
            settlement = personal.code_run_end(read.code_run_id)
            assert settlement is not None
            assert settlement.outcome is CodeRunOutcome.SUCCEEDED, settlement
            assert inference.unserved_turns == 0

            assert isinstance(await runtime.current(parked), CurrentContextState)
            assert runtime.contexts.history_loads(parked) == 0


async def test_channel_replays_old_inference_updates_without_loading_context_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with pytest.MonkeyPatch.context() as first_host:
        async with scripted_inference(root, first_host, ()) as inference:
            async with open_lane_host(root) as host:
                personal_id = await permitted_personal_context(host)
                (workspace,) = await _hand_off(
                    host,
                    inference,
                    personal_id,
                    "Open a replay workspace.",
                    _OPEN_HELD,
                    1,
                    _PARK,
                )
                runtime = host_server_state(host.app).services.runtime
                assert isinstance(runtime, ContextHostRuntime)
                channel = operator_channel_id(workspace)
                before = ContextView(await runtime.current(workspace))
                cursor = encode_message_log_cursor(
                    before.position, context_id=workspace, channel_id=channel
                )
                inference.enqueue_response(
                    execute_python_turn("Working on it.", "print('working')")
                )
                inference.enqueue_response(
                    execute_python_turn("Still working.", "print('another step')")
                )
                inference.enqueue_response(_PARK_AGAIN)
                posted_id = await post_directed_message(
                    host, str(workspace), "Replay this input."
                )
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(workspace),
                    predicate=_parked_after(_ended_inferences(before)),
                    what="two replay CodeRuns followed by a parked workspace",
                )
                (admission,) = (
                    item
                    for item in state.inferences
                    if item.request_message_id == posted_id
                )
                assert admission.lifecycle is not None
                assert admission.lifecycle.terminal_message_id is not None
                assert len(state.code_run_ends) == 2
                started = await runtime.get_message(
                    workspace, admission.admission_message_id
                )
                ended = await runtime.get_message(
                    workspace, admission.lifecycle.terminal_message_id
                )
                assert started is not None and ended is not None
                expected = [started[0], ended[0]]

    dispatch = ContextConversationDispatcher.dispatch_pending_context_conversation

    async def dispatch_other_contexts(
        dispatcher: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        # Observe replay's history reads independently of the workspace's
        # background wake check, which can also request its complete history.
        if context_id != workspace:
            await dispatch(dispatcher, context_id)

    monkeypatch.setattr(
        ContextConversationDispatcher,
        "dispatch_pending_context_conversation",
        dispatch_other_contexts,
    )
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            current = await runtime.current(workspace)
            assert isinstance(current, CurrentContextState)
            path = f"/api/v1/contexts/{workspace}/channels/{channel}/events"
            observed = []
            async with serve_http_app(host.app) as base_url:
                async with served_app_client(
                    base_url, token=http_app_token(host.app)
                ) as client:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        async with client.stream(
                            "GET", path, params={"after_cursor": cursor}
                        ) as response:
                            assert response.status_code == 200
                            event_position = None
                            async for line in response.aiter_lines():
                                if line.startswith("id: "):
                                    event_position, _ = decode_message_log_checkpoint(
                                        MessageLogCursor(line.removeprefix("id: ")),
                                        context_id=workspace,
                                        channel_id=channel,
                                    )
                                if (
                                    line.startswith("data: ")
                                    and event_position in expected
                                ):
                                    assert (
                                        json.loads(line.removeprefix("data: "))[
                                            "message_id"
                                        ]
                                        == posted_id
                                    )
                                    observed.append(event_position)
                                    if len(observed) == 2:
                                        break
            assert observed == expected
            assert runtime.contexts.history_loads(workspace) == 0
