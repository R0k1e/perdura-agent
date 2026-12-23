"""A parent's code replies on the Channel its child Agent owns.

The parent's code sends its child a message; the child answers it; the
parent's code replies to that answer. The reply goes to the child's store,
where the answer is, with the file it attaches, and the parent keeps working.
"""

from pathlib import Path

import pytest
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import code_tool_turn, configure_local_provider
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateSpec

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.messaging"),
    pytest.mark.no_dashboard_release_input,
]

_PARENT_GOAL = "Ask the child and acknowledge its answer"
_CHILD_GOAL = "Answer the parent with pong."
_PARENT_ROUTE = f"instructions]\\n{_PARENT_GOAL}"
_CHILD_ROUTE = f"instructions]\\n{_CHILD_GOAL}"


async def test_code_replies_to_an_answer_on_the_channel_of_its_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "child-channel-reply"
    with GoalRoutedInferenceServer() as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.enqueue_for(
            _PARENT_ROUTE,
            code_tool_turn(
                "Create a child and ask it.",
                f"child = await agents.create({_CHILD_GOAL!r})\n"
                'await child.send(text="ping")',
            ),
        )
        inference.enqueue_for(_PARENT_ROUTE, "The child is asked.")
        inference.enqueue_for(
            _PARENT_ROUTE,
            code_tool_turn(
                "Acknowledge the child's answer.",
                'entry = next(entry for entry in me.context.tail if entry["kind"] == '
                '"message" and entry["text"].endswith("\\npong"))\n'
                '(message_id,) = entry["sources"]\n'
                "from pathlib import Path\n"
                'Path("ack.txt").write_text("ack bytes")\n'
                'await me.get(message_id).reply("ack", files=["ack.txt"])',
            ),
        )
        inference.enqueue_for(_PARENT_ROUTE, "The answer is acknowledged.")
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
        inference.enqueue_for(_CHILD_ROUTE, "Answered the parent.")
        inference.enqueue_for(_CHILD_ROUTE, "The parent acknowledged.")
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
                headers=headers("child-reply-create", "child-reply-create"),
            )
            assert created.status_code == 200, created.text
            parent_id = ContextId(created.json()["context_id"])
            parent = await wait_for_context_state(
                server,
                context_id=str(parent_id),
                predicate=lambda state: any(
                    note.text == "The answer is acknowledged."
                    for note in state.code_runs.notes
                )
                and inference_read_facts(state)[-1].phase is RunPhase.SUCCEEDED,
                what="the parent to acknowledge its child's answer",
            )
            assert [code.outcome for code in parent.code_runs.settled] == [
                CodeRunOutcome.SUCCEEDED,
                CodeRunOutcome.SUCCEEDED,
            ], [code.traceback for code in parent.code_runs.settled]
            (child_id,) = server.services.runtime.state.contexts.descendant_context_ids(
                parent_id
            )
            child = await server.services.runtime.context_snapshot(child_id)
            texts = {
                str(message.message_id): message
                for message in child.communication.all_messages()
                if isinstance(message.content, TextMessageContent)
            }
            (answer,) = [m for m in texts.values() if m.content.text == "pong"]
            (ack,) = [m for m in texts.values() if m.content.text == "ack"]
            assert ack.reply_to == answer.message_id
            assert ack.channel_id == answer.channel_id
            assert [item.name for item in ack.attachments] == ["ack.txt"]
