"""A child's reply that ends a waited code call is named by an id code can read.

The parent's code asks its child and waits. The child's answer ends the
parent's window, and the tool result lists it under `messages_waiting` by the
id of the posted answer: the parent's next code reads that id with `me.get`.
"""

import json
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    ProviderRequest,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateSpec

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.messaging"),
    pytest.mark.no_dashboard_release_input,
]

_PARENT_GOAL = "Ask the child and wait for its answer"
_CHILD_GOAL = "Answer the parent with pong."
_PARENT_ROUTE = f"instructions]\\n{_PARENT_GOAL}"
_CHILD_ROUTE = f"instructions]\\n{_CHILD_GOAL}"
_READ_MARKER = "Read the waiting answer."


def _waiting_ids(payload: object) -> list[str] | None:
    """The `messages_waiting` of the code tool result a request ends with."""

    if not isinstance(payload, dict):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "tool":
        return None
    content = last.get("content")
    if not isinstance(content, str):
        return None
    try:
        body = json.loads(content)
    except ValueError:
        return None
    waiting = body.get("messages_waiting") if isinstance(body, dict) else None
    return [str(item) for item in waiting] if isinstance(waiting, list) else None


class _ReadsWhatWaits(GoalRoutedInferenceServer):
    """Answer the parent's released call with code that reads what waits."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting: list[str] | None = None

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        payload = json.dumps(request.payload)
        waiting = _waiting_ids(request.payload)
        if _PARENT_ROUTE in payload and waiting and self.waiting is None:
            self.waiting = waiting
            return code_tool_turn(
                _READ_MARKER,
                f"answer = me.get({waiting[0]!r})\nprint(answer)",
            )
        return super()._answer_outside_the_script(request)


async def test_a_child_reply_that_ends_a_window_is_read_by_its_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "child-reply-window"
    with _ReadsWhatWaits() as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.enqueue_for(
            _PARENT_ROUTE,
            code_tool_turn(
                "Ask the child and wait.",
                "import asyncio\n"
                f"child = await agents.create({_CHILD_GOAL!r})\n"
                'await child.send(text="ping")\n'
                "await asyncio.Event().wait()",
                wait=600.0,
            ),
        )
        for text in ("The answer is read.", "Nothing more.", "Nothing more."):
            inference.enqueue_for(_PARENT_ROUTE, text)
        inference.enqueue_for(_CHILD_ROUTE, "Ready for the parent.")
        inference.enqueue_for(
            _CHILD_ROUTE,
            code_tool_turn(
                "Answer the parent.",
                "page = await me.parent.messages()\n"
                'request = next(row for row in page["messages"] '
                'if row["data"].get("text") == "ping")\n'
                'await me.get(request["message_id"]).reply("pong")',
            ),
        )
        for text in ("Answered the parent.", "Nothing more.", "Nothing more."):
            inference.enqueue_for(_CHILD_ROUTE, text)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": _PARENT_GOAL,
                    "spec": ContextCreateSpec(
                        model_id="fake-model", mcp_servers=()
                    ).model_dump(mode="json"),
                },
                headers=headers("child-reply-window", "child-reply-window"),
            )
            assert created.status_code == 200, created.text
            parent_id = ContextId(created.json()["context_id"])
            parent = await wait_for_context_state(
                server,
                context_id=str(parent_id),
                predicate=lambda state: any(
                    code.outcome is not CodeRunOutcome.INTERRUPTED
                    for code in state.code_run_ends
                ),
                what="the parent's code to read the waiting answer",
            )
            (read,) = parent.code_run_ends
            assert read.outcome is CodeRunOutcome.SUCCEEDED, read.traceback
            (child_id,) = server.services.runtime.state.contexts.descendant_context_ids(
                parent_id
            )
            child = await view_context(server.services.runtime, child_id)
            (pong,) = [
                message
                for message in child.messages
                if isinstance(message.content, TextMessageContent)
                and message.content.text == "pong"
            ]
            assert inference.waiting == [str(pong.message_id)]
