"""Each Inference a CodeRun's end opens is listed by that CodeRun's title.

A temporary Host with scripted inference starts one background CodeRun from a
message. Its result opens another Inference, which the Dashboard's Inference
list shows by the code it answers and not by the message again.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]


async def test_an_inference_a_code_result_opened_shows_the_code_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    turns = (
        code_tool_turn(
            "Reading.", "print(42)", background=True, title="Read the sales figures"
        ),
        "It is being read.",
        "It was 42.",
    )
    with QueuedInferenceServer(turns) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "What were the sales?")
            names: list[str] = []
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(names) < 2:
                    listed = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/inferences"
                    )
                    assert listed.status_code == 200, listed.text
                    names = [row["name"] for row in listed.json()["items"]]
                    await anyio.sleep(0.05)
            assert names == ["Read the sales figures", "What were the sales?"]
