"""After a Host restart the Dashboard lists every workspace.

A workspace whose Inference went through a provider outage and then ended
opens after a restart with only its current state; its history loads when
something needs it. Home reads the workspace list, attention and applications
before that, so those reads answer and include every workspace: the one that
met the outage and now waits only for a person's answer, and one that ended
with an open Work item beside its timers after a shell command. Opening the
first workspace afterwards shows its Inferences as they were, and Home names the
item the second one works on once it works again.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.app import context_dashboard_queries as dashboard_queries
from perdura.kernel.context.history_not_loaded import ContextHistoryNotLoaded
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_WAIT_FOR_THE_PERSON = execute_python_turn(
    "Asking the person whether the provider is back, then waiting.",
    'item = await work.create("Draft the note", done_when="The note is drafted.")\n'
    'card = me.dashboard.request_confirmation("Draft", body="Is the provider back?")\n'
    "await item.update(waiting_for=card)\n" + return_expression(),
)

_KEEP_THE_LIST = execute_python_turn(
    "Starting the reading list, then keeping it with an hourly reminder.",
    """item = await work.create("Keep the reading list", done_when="The list is kept.")
session = await shell.new_session()
try:
    await session.spawn(["bash", "-lc", "sleep 0.3; printf reading-list"])
finally:
    await session.close()
hourly = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=24),
)
await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=2),
)
"""
    + return_expression(),
)

# The list waits for nothing that ends, so the Agent is reminded of it once. The
# workspace is idle, and opens without its history, only after that Inference.
_ANSWER_THE_REMINDER = execute_python_turn(
    "The hourly reminder keeps the list.", return_expression()
)

_SORT_THE_LIST = execute_python_turn(
    "Sorting the list.",
    "import asyncio\n"
    'await item.update(goal="Sort the reading list")\n'
    "await asyncio.sleep(3600)\n" + return_expression(),
)


def _children(host: LaneHost, parent_id: str) -> set[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return {
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    }


async def _hand_off(
    host: LaneHost,
    inference: QueuedInferenceServer,
    personal_id: str,
    goal: str,
    turns: tuple[ScriptedTurn, ...],
) -> str:
    """Personal opens a workspace, which takes `turns` and ends its Inference."""

    before = _children(host, personal_id)
    inference.enqueue_response(
        execute_python_turn(
            "Handing it off.",
            f"await workspace.open({goal!r})\n" + return_expression(),
        )
    )
    for turn in turns:
        inference.enqueue_response(turn)
    await converse(host, personal_id, goal)
    (workspace_id,) = _children(host, personal_id) - before
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace_id,
        predicate=lambda state: inference.unserved_turns == 0
        and bool(facts := state.inference_facts)
        and all(fact.phase in SETTLED_RUN_PHASES for fact in facts),
        what="the workspace to take its turns and end its Inference",
    )
    return workspace_id


async def _read(host: LaneHost, path: str) -> dict[str, object]:
    response = await host.http.get(path)
    assert response.status_code == 200, (path, response.text)
    body = response.json()
    assert isinstance(body, dict), body
    return body


def _listed(items: object) -> set[str]:
    assert isinstance(items, list), items
    return {str(item["context_id"]) for item in items}


async def test_a_restart_lists_a_workspace_that_met_a_provider_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            # The workspace's first request meets an unavailable provider; the
            # retried request is served and the Inference ends.
            outage = await _hand_off(
                host,
                inference,
                personal_id,
                "Draft the note once the provider is back",
                (503, _WAIT_FOR_THE_PERSON),
            )
            other = await _hand_off(
                host,
                inference,
                personal_id,
                "Keep the reading list",
                (_KEEP_THE_LIST, _ANSWER_THE_REMINDER),
            )
            runs_before = await _read(host, f"/ui-api/v1/contexts/{outage}/inferences")

        async with open_lane_host(root) as host:
            # The scenario: both workspaces open with current state only.
            runtime = host_server_state(host.app).services.runtime
            for workspace in (outage, other):
                opened = await runtime.current(ContextId(workspace))
                assert isinstance(opened, CurrentContextState)
            workspaces = await _read(host, "/ui-api/v1/workspaces")
            home = await _read(host, "/ui-api/v1/workspaces?include_home=true")
            for context_id in (personal_id, outage, other):
                current = await runtime.current(ContextId(context_id))
                assert isinstance(current, CurrentContextState), context_id
            attention = await _read(host, "/ui-api/v1/attention")
            applications = await _read(host, "/ui-api/v1/applications")

            expected = {outage, other}
            assert expected <= _listed(workspaces["items"])
            assert expected <= _listed(home["items"])
            assert expected <= _listed(home["home"])
            assert expected <= _listed(attention["sources"])
            assert expected <= _listed(applications["sources"])
            listed = {
                str(item["context_id"]): item
                for item in workspaces["items"]
                if str(item["context_id"]) in expected
            }
            assert all(
                item["availability"] == "available" for item in listed.values()
            ), listed
            # Waiting on a person's answer is all the first one does; a timer
            # wait is more.
            assert listed[outage]["waits_only_for_reply"]
            assert not listed[other]["waits_only_for_reply"]
            cards = {str(card["context_id"]): card for card in home["home"]}
            assert cards[other]["work"] is None
            assert len(cards[other]["triggers"]) == 2
            runs_after = await _read(host, f"/ui-api/v1/contexts/{outage}/inferences")
            assert runs_after["items"] == runs_before["items"]
            assert runs_after["items"][-1]["phase"] == RunPhase.SUCCEEDED.value

            inference.enqueue_response(_SORT_THE_LIST)
            await post_directed_message(host, other, "Sort it")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=other,
                predicate=lambda state: any(
                    item.goal == "Sort the reading list" for item in state.work_items
                ),
                what="the workspace to sort its list",
            )
            home = await _read(host, "/ui-api/v1/workspaces?include_home=true")
            cards = {str(card["context_id"]): card for card in home["home"]}
            assert cards[other]["work"]["goal"] == "Sort the reading list"


_WAKE_ON_A_TIMER = execute_python_turn(
    "Waiting for a short timer before answering.",
    "await events.subscribe(source=events.source.timer.after(0.2))\n"
    + return_expression(),
)


async def test_a_restart_lists_a_workspace_a_timer_woke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The timer's firing is the input of the workspace's second Inference; it
    # is settled when the Inference ends, and a restart opens the workspace
    # without its settled inputs.
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            woken = await _hand_off(
                host,
                inference,
                personal_id,
                "Answer once the timer fires",
                (_WAKE_ON_A_TIMER, "The timer fired."),
            )

        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            opened = await runtime.current(ContextId(woken))
            assert isinstance(opened, CurrentContextState)
            assert not opened.inbox.history_loaded
            items = (await _read(host, "/ui-api/v1/workspaces"))["items"]
            assert isinstance(items, list), items
            (row,) = (item for item in items if str(item["context_id"]) == woken)
            assert row["availability"] == "available", row


_NOTED = execute_python_turn("Noted.", return_expression())


async def test_a_row_that_cannot_be_read_leaves_the_others_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            unreadable, readable = [
                await _hand_off(host, inference, personal_id, goal, (_NOTED,))
                for goal in ("Keep the reading list", "Keep the second list")
            ]
            waits = dashboard_queries.waits_only_for_reply

            def failing(state: ContextState) -> bool:
                if str(state.record.context_id) == unreadable:
                    raise ContextHistoryNotLoaded(state.record.context_id, "probe")
                return waits(state)

            monkeypatch.setattr(dashboard_queries, "waits_only_for_reply", failing)
            items = (await _read(host, "/ui-api/v1/workspaces"))["items"]
    assert isinstance(items, list), items
    listed = {str(item["context_id"]): item for item in items}
    assert listed[readable]["availability"] == "available"
    assert listed[unreadable]["availability"] == "unavailable"
    assert listed[unreadable]["unavailable_reason"] == "Context row could not be read"
