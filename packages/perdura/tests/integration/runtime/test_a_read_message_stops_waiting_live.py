"""The open conversation says when native work took a Message in.

A temporary Host with scripted inference answers one message with a single
Inference. The Dashboard's open channel event stream states that the message
was taken in, without the reader loading the conversation again.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.http_sdk_lane_app import open_served_lane_host
from helpers.queued_inference import QueuedInferenceServer, configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]


async def test_the_end_of_an_inference_is_streamed_to_the_message_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    with QueuedInferenceServer(("Nothing needs doing.",)) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_served_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            channel = operator_channel_id(ContextId(context_id))
            path = f"/ui-api/v1/contexts/{context_id}/channels/{channel}"
            page = await host.http.get(f"{path}/messages")
            assert page.status_code == 200, page.text
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with host.http.stream(
                    "GET",
                    f"{path}/events",
                    params={"after_cursor": page.json()["stream_cursor"]},
                ) as stream:
                    message_id = await post_directed_message(
                        host, context_id, "Anything to do?"
                    )
                    phases: list[str] = []
                    async for line in stream.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        message = json.loads(line.removeprefix("data: "))
                        if message["message_id"] != message_id:
                            continue
                        phases = [
                            row["phase"] for row in message["run_inbox_deliveries"]
                        ]
                        if phases == ["consumed"]:
                            break
                    assert phases == ["consumed"]
