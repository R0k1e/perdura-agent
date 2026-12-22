"""A workspace the Personal Agent opens is named in the language of the request.

A real Host with scripted Agents: a person writes to the Personal Agent, which
opens a workspace with a goal of its own wording. The workspace's title comes
from the one naming inference, and that inference is given the person's
request, so the request rather than the Agent's goal decides the language of
the labels.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import permitted_personal_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    NamingAnswer,
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.context import ContextTitleSource
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.context")

_REQUEST = "帮我制定一个为期四周的 Rust 学习计划 每周一早上九点提醒我本周要学的内容"
_AGENT_GOAL = (
    "Write a four-week Rust study plan for the person and remind them every "
    "Monday at 09:00 of that week's topics."
)
_TITLE = "Rust 四周学习计划"


async def _open_workspace_for_the_request(
    host: LaneHost,
    inference: QueuedInferenceServer,
    personal_id: str,
    *,
    request: str = _REQUEST,
    goal: str = _AGENT_GOAL,
) -> ContextState:
    runtime = host_server_state(host.app).services.runtime
    opened_before = {
        entry.intent.context_id
        for entry in runtime.state.contexts.entries
        if entry.intent.parent_context_id == ContextId(personal_id)
    }
    inference.enqueue_response(
        code_tool_turn(
            "Hand the request to its own workspace.",
            f"await workspace.open({goal!r})",
        )
    )
    inference.enqueue_response("The workspace is open.")
    inference.answer_when(r"{\"opening\": {\"message_id\"", "Ready to work.")
    message_id = await post_directed_message(host, personal_id, request)
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal_id,
        predicate=lambda state: any(
            note.text == "The workspace is open."
            for note in state.code_runs.notes
            if note.input_message_id == message_id
        ),
        what="Personal to finish opening the workspace",
    )
    (workspace_id,) = [
        str(entry.intent.context_id)
        for entry in runtime.state.contexts.entries
        if entry.intent.parent_context_id == ContextId(personal_id)
        and entry.intent.context_id not in opened_before
    ]
    # Wait for both the naming response and the completed opening inference.
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace_id,
        predicate=lambda state: state.record.title is not None
        and any(note.text == "Ready to work." for note in state.code_runs.notes),
        what="the workspace titled by its naming inference and idle",
    )


def _naming_input(inference: QueuedInferenceServer, goal: str) -> str:
    """The text one naming request gave the model: the one about this goal."""

    (payload,) = [
        text
        for text in (
            json.dumps(payload, ensure_ascii=False)
            for payload in inference.naming_payloads
        )
        if goal in text
    ]
    return payload


@pytest.mark.anyio
async def test_an_opened_workspace_is_named_from_the_persons_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "unset"
    async with scripted_inference(store_root, monkeypatch, ()) as inference:
        inference.naming_answers.extend(
            (
                NamingAnswer("Rust 学习计划", _TITLE),
                NamingAnswer("Rust 学习计划", _TITLE),
            )
        )
        async with open_lane_host(store_root) as host:
            workspace = await _open_workspace_for_the_request(
                host, inference, await permitted_personal_context(host)
            )

    # The title is the naming inference's, and that inference was given the
    # person's request beside the goal the Agent wrote.
    assert (workspace.record.title, workspace.record.title_source) == (
        _TITLE,
        ContextTitleSource.AUTO,
    )
    assert _REQUEST in _naming_input(inference, _AGENT_GOAL)


@pytest.mark.anyio
async def test_a_workspace_is_named_from_what_the_person_had_written_when_it_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    later_request = "Every Friday at 5pm, remind me to send the weekly status update."
    later_goal = "Remind the person every Friday at 17:00 to send the status update."
    store_root = tmp_path / "two-requests"
    async with scripted_inference(store_root, monkeypatch, ()) as inference:
        inference.naming_answers.extend(
            NamingAnswer("Named", "Titled") for _ in range(4)
        )
        async with open_lane_host(store_root) as host:
            personal_id = await permitted_personal_context(host)
            await _open_workspace_for_the_request(host, inference, personal_id)
            await _open_workspace_for_the_request(
                host, inference, personal_id, request=later_request, goal=later_goal
            )

    first = _naming_input(inference, _AGENT_GOAL)
    second = _naming_input(inference, later_goal)
    # The first workspace opened before the person wrote the second request.
    assert _REQUEST in first
    assert later_request not in first
    assert later_request in second
