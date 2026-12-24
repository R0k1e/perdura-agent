"""The model cancels one CodeRun it chooses; the others keep running.

On a real Host two background CodeRuns wait. A later message's inference
names one of them in its `code` call's `cancel`; that CodeRun settles
cancelled with the model as its cause, and the other keeps running.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    return_expression,
    scripted_inference,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_WAIT = "import asyncio\nawait asyncio.sleep(3600)"


async def test_the_model_cancels_the_code_run_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        code_tool_turn("Start the first wait.", _WAIT, background=True),
        code_tool_turn("Start the second wait.", _WAIT, background=True),
        "Both waits run.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start two waits")
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.running) == 2,
                what="both waits to run",
            )
            first, second = (
                running.code_runs.running_submission(claim.claim_id)
                for claim in running.code_runs.running
            )
            assert first is not None and second is not None
            chosen = str(first.code_run_id)
            inference.enqueue_response(
                code_tool_turn(
                    "Stop the first wait.",
                    return_expression("'stopping'"),
                    cancel=(chosen,),
                )
            )
            # The cancelled CodeRun's result is a new input of its own.
            inference.enqueue_response("The first wait is stopped.")
            await post_directed_message(host, context, "Stop the first wait")
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: any(
                    item.claim.code_run_id == first.code_run_id
                    for item in state.code_runs.settled
                ),
                what="the chosen CodeRun to settle",
            )
            (cancelled,) = (
                item
                for item in settled.code_runs.settled
                if item.claim.code_run_id == first.code_run_id
            )
            assert cancelled.outcome is CodeRunOutcome.CANCELLED, cancelled
            assert "model" in cancelled.detail, cancelled.detail
            assert any(
                claim.code_run_id == second.code_run_id
                for claim in settled.code_runs.running
            ), settled.code_runs.running
