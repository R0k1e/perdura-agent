"""One Dashboard connection carries several event streams.

A temporary Host with scripted inference answers one message. The reader then
reconnects to the shared event connection: a subscription to an unknown
resource is refused on its own, and the conversation goes on from the cursor
the reader already has.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_served_lane_host
from helpers.queued_inference import QueuedInferenceServer, configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_UNKNOWN = "/ui-api/v1/unknown/events"


@pytest.mark.parametrize("cursor_in_request", [False, True])
async def test_a_reconnected_conversation_goes_on_beside_a_refused_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cursor_in_request: bool
) -> None:
    store_root = tmp_path / "instance"
    with QueuedInferenceServer(("Noted.", "Noted.")) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_served_lane_host(store_root) as host:
            context_id = await personal_context_id(host)
            channel = operator_channel_id(ContextId(context_id))
            path = f"/ui-api/v1/contexts/{context_id}/channels/{channel}"

            async def cursor() -> str:
                page = await host.http.get(f"{path}/messages")
                assert page.status_code == 200, page.text
                return page.json()["stream_cursor"]

            before = await cursor()
            first = await post_directed_message(host, context_id, "The first one")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(state.runs) == 1
                and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                what="the first message to be read",
            )
            after = await cursor()
            second = await post_directed_message(host, context_id, "The second one")

            url = f"{path}/events"
            subscription = {"url": url}
            if cursor_in_request:
                subscription["after_cursor"] = before
            refusals: list[tuple[int, bool]] = []
            seen: list[str] = []
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with host.http.stream(
                    "POST",
                    "/ui-api/v1/events/stream",
                    json={"subscriptions": [{"url": _UNKNOWN}, subscription]},
                    headers={
                        "Last-Event-ID": json.dumps({"url": url, "after_cursor": after})
                    },
                ) as stream:
                    assert stream.status_code == 200
                    async for line in stream.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        frame = json.loads(line.removeprefix("data: "))
                        if frame["url"] == _UNKNOWN:
                            refusals.append((frame["status"], frame["ended"]))
                        elif frame["frame"] is not None:
                            seen.extend(
                                json.loads(data.removeprefix("data: "))["message_id"]
                                for data in frame["frame"].splitlines()
                                if data.startswith("data: ")
                            )
                        if second in seen and refusals:
                            break
            assert refusals == [(404, True)]
            # The cursor the request names goes before the one the browser kept.
            assert (first in seen) is cursor_in_request
