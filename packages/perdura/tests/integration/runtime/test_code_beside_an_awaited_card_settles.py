"""Code that runs beside a CodeRun awaiting a card settles without the answer.

A temporary Host with scripted inference starts one CodeRun that awaits a
person's answer and one that finishes by itself. The second one settles, and
opens its Inference, while the card is still open.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_a_sibling_settles_while_the_card_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read.",
                "import asyncio\nawait asyncio.sleep(3)\n'read'",
                background=True,
                title="Read",
            ),
            code_tool_turn(
                "Ask.",
                "card = me.dashboard.request_confirmation('Send?', 'Send it?')\n"
                "await card",
                background=True,
                title="Ask",
            ),
            "I asked and I am reading.",
            "Read.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Read and ask")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the reading CodeRun to settle beside the open card",
            )
            (settled,) = state.code_runs.settled
            assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
            assert settled.value_excerpt == "'read'"
            assert len(state.code_runs.pending) == 1
