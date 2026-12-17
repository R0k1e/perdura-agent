"""After a Host restart the Dashboard lists every workspace.

A workspace whose Run went through a provider outage and then suspended opens
after a restart with only its current state; its history loads when something
needs it. Home reads the workspace list, attention and applications before
that, so those reads answer and include every workspace: the suspended one and
one that parked with an open Work item waiting on a timer after a shell
operation. Opening the suspended workspace afterwards shows its Run as it was.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.state import CurrentContextState
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_PARK = execute_python_turn("Waiting for the person.", "await suspend()")

_WAIT_FOR_COMMAND = execute_python_turn(
    "Starting the reading list and waiting for its initial command.",
    """item = await work.create("Keep the reading list", done_when="The list is kept.")
await item.start()
session = await shell.new_session()
job = await session.spawn(["bash", "-lc", "sleep 0.3; printf reading-list"], timeout=None)
await item.wait(job)
await suspend()""",
)

_KEEP_WORK_AND_PARK = execute_python_turn(
    "Keeping the list with an hourly reminder, then parking.",
    """await session.close()
hourly = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=24),
    action=events.action.msg(text="Check the reading list."),
)
await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=2),
    action=events.action.spawn(["true"]),
)
await item.wait(hourly)
await suspend()""",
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
    """Personal opens a workspace, which takes `turns` and parks."""

    before = _children(host, personal_id)
    inference.enqueue_response(
        execute_python_turn(
            "Handing it off.", f"await workspace.open({goal!r})\nreturn"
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
        and bool(state.runs)
        and state.runs[-1].phase is RunPhase.WAITING
        and all(step.terminal is not None for step in state.steps),
        what="the workspace to take its turns and park",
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


async def test_a_restart_lists_a_workspace_suspended_after_a_provider_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            # The workspace's first request meets an unavailable provider; the
            # retried request is served and the Run suspends.
            suspended = await _hand_off(
                host,
                inference,
                personal_id,
                "Draft the note once the provider is back",
                (503, _PARK),
            )
            other = await _hand_off(
                host,
                inference,
                personal_id,
                "Keep the reading list",
                (_WAIT_FOR_COMMAND, _KEEP_WORK_AND_PARK),
            )
            runs_before = await _read(host, f"/ui-api/v1/contexts/{suspended}/runs")

        async with open_lane_host(root) as host:
            # The scenario: both workspaces open with current state only.
            runtime = host_server_state(host.app).services.runtime
            for workspace in (suspended, other):
                opened = await runtime.current(ContextId(workspace))
                assert isinstance(opened, CurrentContextState)
            workspaces = await _read(host, "/ui-api/v1/workspaces")
            home = await _read(host, "/ui-api/v1/workspaces?include_home=true")
            for context_id in (personal_id, suspended, other):
                current = await runtime.current(ContextId(context_id))
                assert isinstance(current, CurrentContextState), context_id
            attention = await _read(host, "/ui-api/v1/attention")
            applications = await _read(host, "/ui-api/v1/applications")

            expected = {suspended, other}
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
            # A bare park awaits only someone speaking; a timer wait is more.
            assert listed[suspended]["waits_only_for_reply"]
            assert not listed[other]["waits_only_for_reply"]
            cards = {str(card["context_id"]): card for card in home["home"]}
            assert cards[other]["work"] is not None
            assert cards[other]["work"]["goal"] == "Keep the reading list"
            operation_waits = [
                subject
                for entry in cards[other]["work"]["activity"]
                for subject in (entry.get("wait") or {}).get("subjects", ())
                if subject["kind"] == "operation"
            ]
            assert operation_waits
            assert all(subject["tool_names"] for subject in operation_waits)
            runs_after = await _read(host, f"/ui-api/v1/contexts/{suspended}/runs")
            assert runs_after["items"] == runs_before["items"]
            assert runs_after["items"][-1]["phase"] == RunPhase.WAITING.value
