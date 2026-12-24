"""A follow-up is answered while the Agent's long CodeRun keeps running.

On a real Host one background CodeRun waits for an hour. A later message is
answered by its own inference beside it, and the CodeRun is still running
after that answer: a Context's code and its conversation run in separate lanes.
"""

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

_WAIT = "import asyncio\nawait asyncio.sleep(3600)"


async def test_a_follow_up_is_answered_while_code_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        code_tool_turn("Start the long job.", _WAIT, background=True),
        "The job runs.",
        "It is still running.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start the long job")
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: (
                    len(state.code_runs.running) == 1
                    and state.code_runs.active_inference() is None
                ),
                what="the long job to run",
            )
            (job,) = running.code_runs.running
            follow_up = await post_directed_message(host, context, "How is it going?")
            after = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: answered(state, follow_up),
                what="the follow-up to be answered",
            )
            assert inference.exhausted_requests == 0
            assert [claim.claim_id for claim in after.code_runs.running] == [
                job.claim_id
            ]
            assert not after.code_runs.settled
