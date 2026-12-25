"""A text longer than a call's record keeps inline reaches the Agent it is for.

The Host keeps a long text of a call apart from its record, so the record alone
does not repeat what the call was asked. A delegation, a message and the wait
for its reply must work with such a text as with a short one.
"""

import json
from pathlib import Path

import pytest
from helpers.delegated_work import DelegatedWorkInference
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, configure_local_provider
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextCreateSpec

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_PARENT_GOAL = "Hand over the long text"
_CHILD_GOAL = "Count what the parent sends."
_LONG = "('entry ' * 8000)"
_LENGTH = 48_000


async def _parent_value(host: LaneHost) -> str | None:
    """What the parent's code ended with."""

    created = await host.http.post(
        "/api/v1/contexts",
        json={
            "instructions": _PARENT_GOAL,
            "spec": ContextCreateSpec(model_id="fake-model", mcp_servers=()).model_dump(
                mode="json"
            ),
        },
        headers=headers("long-text", "long-text"),
    )
    assert created.status_code == 200, created.text
    parent = await wait_for_context_state(
        host_server_state(host.app),
        context_id=created.json()["context_id"],
        predicate=lambda state: bool(state.code_run_ends),
        what="the parent's code to end",
    )
    ended = parent.code_run_ends[0]
    assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return ended.value_excerpt


async def test_a_long_input_is_delegated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference(
        code_tool_turn(
            "Delegate it.",
            f"child = await agents.create({_CHILD_GOAL!r})\n"
            f"task = await child.delegate('count-' + 'entries', inputs={{'text': {_LONG}}})\n"
            "await task",
            wait=600.0,
        ),
        *("Noted.",) * 6,
        tasks={"count-entries": "await item.complete(result='Counted')"},
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            assert await _parent_value(host) == repr("Counted")
        # The owner of the task was shown the whole input.
        assert any(
            "entry " * 8000 in json.dumps(payload)
            for payload in inference.received_payloads
        )


async def test_a_long_message_is_sent_and_its_reply_awaited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with GoalRoutedInferenceServer() as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.enqueue_for(
            _PARENT_GOAL,
            code_tool_turn(
                "Send it.",
                f"child = await agents.create({_CHILD_GOAL!r})\n"
                f"sent = await child.send(text={_LONG})\n"
                "(await sent.response())['text']",
                wait=600.0,
            ),
        )
        inference.enqueue_for(_CHILD_GOAL, "Ready for the parent.")
        inference.enqueue_for(
            _CHILD_GOAL,
            code_tool_turn(
                "Answer it.",
                "page = await me.parent.messages()\n"
                "asked = next(row for row in page['messages'] "
                "if row['data'].get('text', '').startswith('entry entry'))\n"
                "await me.get(asked['message_id']).reply(str(len(asked['data']['text'])))",
            ),
        )
        for goal in (_PARENT_GOAL, _CHILD_GOAL):
            for _ in range(3):
                inference.enqueue_for(goal, "Nothing more.")
        async with open_lane_host(tmp_path) as host:
            assert await _parent_value(host) == repr(str(_LENGTH))
