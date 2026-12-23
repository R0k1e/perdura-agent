"""An inline CodeRun result returns control to the inference without another message."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
async def test_a_tools_only_code_run_continues_to_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read the conversation.", "await me.dashboard.messages(limit=1)"
            ),
            "The conversation has been read.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            asked = await post_directed_message(host, context, "Read my conversation.")
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "The conversation has been read."
                    for note in state.code_runs.notes
                ),
                what="the inference to continue after reading the conversation",
            )
            assert inference.request_count == 2
            (settled,) = observed.code_runs.settled
            assert settled.outcome is CodeRunOutcome.SUCCEEDED
            (note,) = observed.code_runs.notes
            assert str(note.input_message_id) == asked


@pytest.mark.anyio
async def test_a_replying_code_run_continues_to_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Reply to the message.",
                """page = await me.dashboard.messages(limit=10)
question = next(row for row in page["messages"]
                if row["data"].get("text") == "Please reply.")
await me.dashboard.send("Answered.", reply_to=question["message_id"])""",
            ),
            code_tool_turn("Record that I continued.", "resumed = True\nresumed"),
            "I sent the reply and continued.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            asked = await post_directed_message(host, context, "Please reply.")
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "I sent the reply and continued."
                    for note in state.code_runs.notes
                ),
                what="the inference to continue after sending its reply",
            )
            assert inference.request_count == 3
            reply, continued = observed.code_runs.settled
            assert reply.outcome is CodeRunOutcome.SUCCEEDED
            assert continued.outcome is CodeRunOutcome.SUCCEEDED
            assert continued.value_excerpt == "True"
            (note,) = observed.code_runs.notes
            assert str(note.input_message_id) == asked
            (sent,) = [
                message
                for message in observed.communication.all_messages()
                if str(message.reply_to) == asked
            ]
            assert getattr(sent.content, "text", None) == "Answered."
