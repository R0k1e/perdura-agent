"""A message that would wake the Agent ends the window of a waiting code call.

An inference that calls the code tool with a long `wait` stops waiting as soon
as a new input that wakes the model arrives: the tool result says the code
runs on and that input is waiting, the code itself keeps running untouched,
and the person's question is answered while the code still runs.
"""

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

# Code that only a cancellation or the Host's stop ends.
_RUNS_ON = "import asyncio\nawait asyncio.Event().wait()"
# The longest window a call may ask for, past any observation budget: only
# the new message can end it.
_LONGEST_WAIT = 600.0


def _tool_result(payload: object) -> dict[str, object]:
    """The code tool's result: the last message of one provider request."""

    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    last = messages[-1]
    assert isinstance(last, dict)
    assert last["role"] == "tool"
    content = last["content"]
    assert isinstance(content, str)
    body = json.loads(content)
    assert isinstance(body, dict)
    return body


async def test_a_question_is_answered_while_a_waited_code_call_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        code_tool_turn("Run the long job.", _RUNS_ON, wait=_LONGEST_WAIT),
        "The job runs on; the question is read next.",
        "It is still running.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start the long job")
            server = host_server_state(host.app)
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.running),
                what="the waited CodeRun to run",
            )
            (claim,) = running.code_runs.running
            question = await post_directed_message(host, context, "How far is it?")
            replied = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, question),
                what="an answer to the question while the code runs",
            )
            # The code was not touched: the same claim still runs it.
            assert replied.code_runs.running == (claim,)
            assert not replied.code_runs.settled
            submission = replied.code_runs.submission(claim.code_run_id)
            assert submission is not None
            assert not submission.awaited_inline
            result = _tool_result(inference.received_payloads[1])
            assert result["code_run_id"] == str(claim.code_run_id)
            assert "outcome" not in result
            waiting = result["messages_waiting"]
            assert isinstance(waiting, list)
            assert len(waiting) == 1
