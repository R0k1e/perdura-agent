"""A canonical own reply remains context without becoming a new wake."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
async def test_a_reply_does_not_wake_its_sending_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (
        code_tool_turn(
            "Reply once.",
            """page = await me.dashboard.messages(limit=10)
question = next(row for row in page["messages"]
                if row["data"].get("text") == "What is the capital of France?")
await me.dashboard.send("Paris", reply_to=question["message_id"])""",
        ),
        "The question is answered.",
        code_tool_turn(
            "Answer the follow-up.",
            """page = await me.dashboard.messages(limit=10)
question = next(row for row in page["messages"]
                if row["data"].get("text") == "Are you sure?")
await me.dashboard.send("Still Paris", reply_to=question["message_id"])""",
        ),
        "The follow-up is answered.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            asked = await post_directed_message(
                host, context, "What is the capital of France?"
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "The question is answered."
                    for note in state.code_runs.notes
                ),
                what="the inference that answered the question to end",
            )
            # The reply has committed before the next input arrives. If it
            # wakes its sender, that wake consumes a scripted turn or shares
            # an inference with the follow-up.
            follow_up = await post_directed_message(host, context, "Are you sure?")
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "The follow-up is answered."
                    for note in state.code_runs.notes
                ),
                what="the inference that answered the follow-up to end",
            )
            assert inference.request_count == 4
            assert len(observed.code_runs.settled) == 2
            assert all(
                settled.outcome is CodeRunOutcome.SUCCEEDED
                for settled in observed.code_runs.settled
            )
            notes = observed.code_runs.notes
            assert [str(note.input_message_id) for note in notes] == [asked, follow_up]
            endpoint = context_endpoint_id(observed.record.context_id)
            own_messages = [
                message
                for message in observed.communication.all_messages()
                if message.sender_endpoint_id == endpoint
            ]
            assert [
                (str(message.reply_to), getattr(message.content, "text", None))
                for message in own_messages
            ] == [(asked, "Paris"), (follow_up, "Still Paris")]
            assert {message.message_id for message in own_messages}.isdisjoint(
                note.input_message_id for note in notes
            )
